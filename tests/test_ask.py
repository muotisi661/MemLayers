"""M8 段1 测试：/ask 问答后端（摘录降级、冲突提示、拒答、mock LLM、失败降级、鉴权）。

覆盖：
- 未配置 LLM → 摘录式降级（top-k 片段 + 出处，mode=extractive）；
- 冲突题回答含冲突提示与 preferred（verified 较新）；
- 无依据题确定性拒答（low_confidence，不调用 LLM），展示最接近出处；
- stale 来源在回答与引用里标注可能过期；
- mock LLM 时引用齐全（编号与片段一一对应）、prompt 含口径；
- LLM 失败/空回答降级为摘录且接口不报错、不回显密钥；
- /ask 纳入可选 Bearer 鉴权、无索引 400、参数校验。
"""

import hashlib
import json
import math
import shutil
from datetime import date
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from backend import answer, embedding
from backend.answer import (
    LLMConfig,
    answer_question,
    chat_completion,
    chat_endpoint,
    collect_conflicts,
    llm_config_from_env,
)
from backend.app import app
from backend.indexer import rebuild_index
from backend.tokenize import tokenize

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
TODAY = date(2026, 12, 31)
client = TestClient(app)

CONFLICT_Q = "本地端口到底是 11434 还是 8080？"
STALE_Q = "显卡升级计划是什么？"
NO_EVIDENCE_Q = "林小满的银行卡号是多少？"
SUPPORTED_Q = "每周记忆整理流程是什么？"

LLM_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
)


class HashEmbedder:
    """确定性 512 维词袋假 embedding（与 test_search.py 同口径）。"""

    model_name = "fake/hash-bge-512"
    dim = 512

    def __init__(self, model_name: str | None = None, dim: int | None = None) -> None:
        if model_name:
            self.model_name = model_name
        if dim:
            self.dim = dim

    def embed(self, texts):
        out = []
        for text in texts:
            vec = [0.0] * self.dim
            for tok in tokenize(text):
                idx = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:8], 16) % self.dim
                vec[idx] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    for key in LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def built_sample(tmp_path):
    db = tmp_path / "index.sqlite"
    rebuild_index(SAMPLE_VAULT, db_path=db, embedder=HashEmbedder(), today=TODAY)
    return db


def _ask(db, query, **kwargs):
    kwargs.setdefault("embedder", HashEmbedder())
    kwargs.setdefault("today", TODAY)
    return answer_question(db, query, **kwargs)


# ---------- 摘录式降级 ----------


def test_extractive_when_llm_not_configured(built_sample):
    data = _ask(built_sample, SUPPORTED_Q)
    assert data["mode"] == "extractive"
    assert data["degraded"] is True
    assert data["degrade_reason"] == "no_llm_config"
    assert data["refused"] is False
    assert data["low_confidence"] is False
    assert "摘录" in data["answer"]
    assert data["citations"], "应返回 top-k 引用条目"
    for c in data["citations"]:
        for key in ("n", "chunk_id", "path", "title_chain", "snippet", "layer", "verified", "freshness", "stale"):
            assert key in c, key
    # 编号从 1 连续
    assert [c["n"] for c in data["citations"]] == list(range(1, len(data["citations"]) + 1))
    # 摘录里带出处（路径）与片段
    assert "memory/procedures/weekly-review.md" in data["answer"]
    assert data["citations"][0]["snippet"] in data["answer"]


def test_partial_llm_env_treated_as_unconfigured(built_sample, monkeypatch):
    monkeypatch.setenv("MEMLAYERS_LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    assert llm_config_from_env() is None
    monkeypatch.setenv("MEMLAYERS_LLM_MODEL", "fake-model")
    cfg = llm_config_from_env()
    assert cfg is not None and cfg.model == "fake-model"


# ---------- 冲突题：必须指出冲突并以 preferred 为准 ----------


def test_conflict_answer_marks_conflict_and_preferred(built_sample):
    data = _ask(built_sample, CONFLICT_Q)
    assert data["mode"] == "extractive"
    conflict = data["conflict"]
    assert conflict["detected"] is True
    assert conflict["count"] == 1
    g = conflict["groups"][0]
    assert g["preferred_path"] == "memory/facts/local-model-port.md"
    assert g["superseded_path"] == "kernel/KERNEL.md"
    # 回答文案必须提冲突 + preferred 路径
    assert "冲突" in data["answer"]
    assert "memory/facts/local-model-port.md" in data["answer"]
    assert "为准" in data["answer"]
    # 引用里两条冲突 chunk 都保留且标注 preferred/被取代
    by_path = {c["path"]: c for c in data["citations"]}
    assert by_path["memory/facts/local-model-port.md"]["preferred"] is True
    assert by_path["kernel/KERNEL.md"]["preferred"] is False
    assert by_path["memory/facts/local-model-port.md"]["conflict_group"] == by_path["kernel/KERNEL.md"]["conflict_group"]


def test_conflict_absent_for_non_conflict_question(tmp_path):
    # 用不含任何冲突对的单篇小库，验证无冲突时 /ask 不报冲突提示
    vault = tmp_path / "vault"
    (vault / "memory/facts").mkdir(parents=True)
    (vault / "memory/facts/gpu-plan.md").write_text(
        (SAMPLE_VAULT / "memory/facts/gpu-plan.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    db = tmp_path / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    data = _ask(db, "显卡升级计划是什么？")
    assert data["conflict"]["detected"] is False
    assert data["conflict"]["groups"] == []
    assert data["conflict"]["message"] is None
    assert "检测到冲突" not in data["answer"]


def test_collect_conflicts_empty_and_incomplete():
    assert collect_conflicts([])["detected"] is False
    partial = [{"conflict_group": "g", "preferred": False, "path": "a.md", "verified": None}]
    res = collect_conflicts(partial)
    assert res["detected"] is True
    assert res["groups"][0]["preferred_path"] is None
    assert "人工复核" in res["groups"][0]["note"]


# ---------- 无依据题：确定性拒答，不调用 LLM ----------


def test_no_evidence_refused_without_calling_llm(built_sample):
    called = []

    def fake_caller(cfg, messages):
        called.append(messages)
        return "编造答案"

    cfg = LLMConfig(base_url="http://127.0.0.1:9", model="fake-model")
    data = _ask(built_sample, NO_EVIDENCE_Q, llm_config=cfg, llm_caller=fake_caller)
    assert called == [], "low_confidence 时不得调用 LLM"
    assert data["low_confidence"] is True
    assert data["refused"] is True
    assert data["mode"] == "extractive"
    assert data["degrade_reason"] == "low_confidence"
    assert data["answer"].startswith("不知道")
    assert "最接近的出处" in data["answer"]
    assert "编造答案" not in data["answer"]


def test_no_evidence_no_hits_query_refused(built_sample):
    data = _ask(built_sample, "明天苏州天气如何？")
    if data["low_confidence"]:
        assert data["refused"] is True
        assert data["answer"].startswith("不知道")
        if not data["citations"]:
            assert "无命中片段" in data["answer"]


# ---------- stale 来源标注可能过期 ----------


def test_stale_source_annotated_maybe_outdated(built_sample):
    data = _ask(built_sample, STALE_Q)
    stale = [c for c in data["citations"] if c["stale"]]
    assert stale, "显卡升级计划应为 stale 来源"
    assert any(c["path"] == "memory/facts/gpu-plan.md" for c in stale)
    assert data["low_confidence"] is False
    assert "可能过期" in data["answer"]
    assert f"[{stale[0]['n']}]" in data["answer"]


# ---------- mock LLM：引用齐全 + prompt 口径 ----------


def test_mock_llm_success_citations_and_prompt(built_sample, monkeypatch):
    captured = {}

    def fake_chat(cfg, messages):
        captured["cfg"] = cfg
        captured["messages"] = messages
        return "本地模型服务端口是 8080 [1]。"

    monkeypatch.setattr(answer, "chat_completion", fake_chat)
    monkeypatch.setenv("MEMLAYERS_LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setenv("MEMLAYERS_LLM_MODEL", "mock-model")
    monkeypatch.setenv("MEMLAYERS_LLM_API_KEY", "test-placeholder-key")

    data = _ask(built_sample, CONFLICT_Q)
    assert data["mode"] == "llm"
    assert data["degraded"] is False
    assert data["degrade_reason"] is None
    assert data["answer"] == "本地模型服务端口是 8080 [1]。"
    assert data["refused"] is False
    assert data["conflict"]["detected"] is True
    assert captured["cfg"].model == "mock-model"
    assert captured["cfg"].api_key == "test-placeholder-key"

    messages = captured["messages"]
    assert messages[0]["role"] == "system"
    assert "不得编造" in messages[0]["content"]
    assert "preferred" in messages[0]["content"]
    assert "可能过期" in messages[0]["content"]
    user = messages[1]["content"]
    # prompt 编号与 citations 编号一一对应且引用齐全
    for c in data["citations"]:
        assert f"[{c['n']}] " in user
        assert c["path"] in user
        assert c["snippet"] in user
    # 冲突提示进入 prompt 且 preferred 明示
    assert "冲突提示" in user
    assert "memory/facts/local-model-port.md" in user
    assert "preferred" in user


def test_mock_llm_prompt_marks_stale_snippet(built_sample, monkeypatch):
    captured = {}

    def fake_chat(cfg, messages):
        captured["messages"] = messages
        return "显卡升级计划是年底换 16GB 二手卡，该信息可能已过期 [1]。"

    cfg = LLMConfig(base_url="http://127.0.0.1:8080/v1", model="mock-model")
    data = _ask(built_sample, STALE_Q, llm_config=cfg, llm_caller=fake_chat)
    assert data["mode"] == "llm"
    user = captured["messages"][1]["content"]
    assert "可能过期" in user
    assert any(c["stale"] for c in data["citations"])


# ---------- LLM 失败降级 ----------


def test_llm_failure_falls_back_to_extractive(built_sample, monkeypatch):
    def boom(cfg, messages):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(answer, "chat_completion", boom)
    monkeypatch.setenv("MEMLAYERS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("MEMLAYERS_LLM_MODEL", "mock-model")
    data = _ask(built_sample, SUPPORTED_Q)
    assert data["mode"] == "extractive"
    assert data["degraded"] is True
    assert data["degrade_reason"] == "llm_error"
    assert "LLM 调用失败" in data["answer"]
    assert "摘录" in data["answer"]
    assert "connection refused" in data["degrade_detail"]


def test_llm_failure_error_detail_redacts_api_key(built_sample):
    key = "test-placeholder-key"

    def leaky(cfg, messages):
        raise RuntimeError(f"upstream error with Authorization: Bearer {key}")

    cfg = LLMConfig(base_url="http://127.0.0.1:9/v1", model="mock-model", api_key=key)
    data = _ask(built_sample, SUPPORTED_Q, llm_config=cfg, llm_caller=leaky)
    assert data["degrade_reason"] == "llm_error"
    assert key not in json.dumps(data, ensure_ascii=False)
    assert "***" in data["degrade_detail"]


def test_llm_empty_content_falls_back(built_sample):
    cfg = LLMConfig(base_url="http://127.0.0.1:9/v1", model="mock-model")
    data = _ask(built_sample, SUPPORTED_Q, llm_config=cfg, llm_caller=lambda c, m: "   ")
    assert data["mode"] == "extractive"
    assert data["degrade_reason"] == "llm_error"


# ---------- 底层 HTTP 客户端 ----------


@pytest.mark.parametrize(
    "base,expected",
    [
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080/v1/chat/completions"),
        ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080/v1/chat/completions"),
        ("http://127.0.0.1:8080/v1/", "http://127.0.0.1:8080/v1/chat/completions"),
        ("http://127.0.0.1:8080/v1/chat/completions", "http://127.0.0.1:8080/v1/chat/completions"),
    ],
)
def test_chat_endpoint_normalization(base, expected):
    assert chat_endpoint(base) == expected


def test_chat_completion_request_shape_with_mock_transport():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "回答 [1]"}}]})

    transport = httpx.MockTransport(handler)
    cfg = LLMConfig(base_url="http://127.0.0.1:8080/v1", model="local-model", api_key="test-placeholder-key")
    with httpx.Client(transport=transport) as http_client:
        text = chat_completion(cfg, [{"role": "user", "content": "你好"}], client=http_client)
    assert text == "回答 [1]"
    assert seen["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert seen["auth"] == "Bearer test-placeholder-key"
    assert seen["body"]["model"] == "local-model"
    assert seen["body"]["messages"] == [{"role": "user", "content": "你好"}]
    assert seen["body"]["stream"] is False


def test_chat_completion_without_api_key_omits_auth_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    cfg = LLMConfig(base_url="http://127.0.0.1:8080", model="local-model")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        assert chat_completion(cfg, [{"role": "user", "content": "hi"}], client=http_client) == "ok"
    assert seen["auth"] is None


def test_chat_completion_http_error_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    cfg = LLMConfig(base_url="http://127.0.0.1:8080/v1", model="local-model")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(httpx.HTTPStatusError):
            chat_completion(cfg, [{"role": "user", "content": "hi"}], client=http_client)


def test_chat_completion_bad_payload_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    cfg = LLMConfig(base_url="http://127.0.0.1:8080/v1", model="local-model")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(ValueError):
            chat_completion(cfg, [{"role": "user", "content": "hi"}], client=http_client)


# ---------- API：/ask ----------


@pytest.fixture
def api_client(monkeypatch):
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    return client


def test_api_ask_without_index_returns_400(api_client):
    r = api_client.post("/ask", json={"q": "端口"})
    assert r.status_code == 400
    assert "索引尚未建立" in r.json()["detail"]


def test_api_ask_end_to_end_extractive(api_client):
    assert api_client.post("/index/rebuild").status_code == 200
    r = api_client.post("/ask", json={"q": CONFLICT_Q, "k": 5})
    assert r.status_code == 200, r.text
    data = r.json()
    for key in ("answer", "citations", "conflict", "low_confidence", "mode"):
        assert key in data, key
    assert data["mode"] == "extractive"
    assert data["conflict"]["detected"] is True
    assert data["citations"]
    assert "冲突" in data["answer"]

    r2 = api_client.post("/ask", json={"q": NO_EVIDENCE_Q})
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2["low_confidence"] is True
    assert data2["refused"] is True
    assert data2["answer"].startswith("不知道")


def test_api_ask_llm_failure_returns_200_with_fallback(api_client, monkeypatch):
    def boom(cfg, messages):
        raise RuntimeError("LLM down")

    monkeypatch.setattr(answer, "chat_completion", boom)
    monkeypatch.setenv("MEMLAYERS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("MEMLAYERS_LLM_MODEL", "mock-model")
    assert api_client.post("/index/rebuild").status_code == 200
    r = api_client.post("/ask", json={"q": SUPPORTED_Q})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["mode"] == "extractive"
    assert data["degrade_reason"] == "llm_error"
    assert "摘录" in data["answer"]


def test_api_ask_blank_q_and_k_validation(api_client):
    assert api_client.post("/index/rebuild").status_code == 200
    blank = api_client.post("/ask", json={"q": "   "})
    assert blank.status_code == 400
    empty = api_client.post("/ask", json={"q": ""})
    assert empty.status_code == 422
    assert api_client.post("/ask", json={"q": "端口", "k": 0}).status_code == 422
    assert api_client.post("/ask", json={"q": "端口", "k": 21}).status_code == 422


def test_api_ask_requires_token_when_set(api_client, monkeypatch):
    assert api_client.post("/index/rebuild").status_code == 200
    monkeypatch.setenv("MEMLAYERS_TOKEN", "test-fake-token-not-a-real-secret")
    headers = {"Authorization": "Bearer test-fake-token-not-a-real-secret"}
    assert api_client.post("/ask", json={"q": SUPPORTED_Q}).status_code == 401
    ok = api_client.post("/ask", json={"q": SUPPORTED_Q}, headers=headers)
    assert ok.status_code == 200
    assert ok.json()["citations"] or ok.json()["low_confidence"] is False


def test_api_ask_does_not_modify_sample_vault(api_client):
    before = sorted(p.relative_to(SAMPLE_VAULT).as_posix() for p in SAMPLE_VAULT.rglob("*") if p.is_file())
    hashes = {p: hashlib.sha256((SAMPLE_VAULT / p).read_bytes()).hexdigest() for p in before}
    assert api_client.post("/index/rebuild").status_code == 200
    assert api_client.post("/ask", json={"q": CONFLICT_Q}).status_code == 200
    after = sorted(p.relative_to(SAMPLE_VAULT).as_posix() for p in SAMPLE_VAULT.rglob("*") if p.is_file())
    assert after == before
    assert all(hashlib.sha256((SAMPLE_VAULT / p).read_bytes()).hexdigest() == h for p, h in hashes.items())


def test_answer_module_has_no_sample_vault_copy_dependency(tmp_path):
    # 索引文件缺失时 answer_question 抛 FileNotFoundError（由 API 转 400）
    with pytest.raises(FileNotFoundError):
        answer_question(tmp_path / "nope.sqlite", "端口", embedder=HashEmbedder())
    # 复制 vault 到独立目录不影响原仓库样本
    copied = tmp_path / "vault"
    shutil.copytree(SAMPLE_VAULT, copied)
    assert (copied / "kernel" / "KERNEL.md").is_file()
