"""M13 段1 测试：摄入任务模型 + 文本/网页摄入 + 提炼（LLM/摘录）+ 预检 + 待审 API。

覆盖：
- POST /ingest 建任务：文本/网页档同步完成（状态 pending，execution=sync）；媒体档异步
  （execution=async，立即返回 running，见 test_media.py）；任务/候选存沙盒目录，
  默认不落盘记忆库、源 vault 与 sample-vault 原件零改动；
- GET /ingest/{id}、GET /ingest?status=pending、approve（走 run_feed 落沙盒）、discard；
- 输入两档：text 直接投喂；url 抓本地合成 HTML 抽正文（标题 h1、段落、去脚本/导航），
  抓取失败（非法协议/404/网络/内容类型/无正文）返回明确错误与降级提示，不静默；
- 提炼：未配置 LLM 摘录式降级（标题+首段+来源），LLM 正常 JSON 解析，非法 JSON/调用失败降级，
  错误详情不回显密钥；
- 预检：similar（已有相似条目路径+分数）与 conflict（同主题不同端口值）只标注不拦截，
  索引/模型不可用时预检降级不阻断；approve 在冲突候选存在时仍可落盘；
- 安全：/ingest 纳入可选 Bearer 鉴权，approve 持 write_lock，L0 满未落盘保持 pending 返回 409。
"""

import hashlib
import json
import math
import os
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import embedding, ingest, write_lock
from backend.app import app
from backend.indexer import rebuild_index
from backend.tokenize import tokenize

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
FAKE_TOKEN = "test-fake-token-not-a-real-secret"
FAKE_LLM_KEY = "test-fake-key-not-a-real-secret"
client = TestClient(app)

LLM_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
)
PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

PORT_TEXT = "本地模型服务端口改为 9999，客户端需要同步更新连接地址。\n\n第二段：迁移完成后重启服务。"
PLAIN_TEXT = "今天中午吃了番茄炒蛋和米饭，味道不错。"

HTML_FIXTURE = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>示例站点 - 文章页</title></head>
<body>
<nav><a href="/x">首页</a><a href="/y">关于我们</a></nav>
<script>var secret = "脚本内容不应出现";</script>
<article>
<h1>本地模型服务迁移说明</h1>
<p>我们把本地模型服务迁移到了 9999 端口，旧的 8080 端口已经停用。</p>
<p>迁移后客户端需要更新连接地址，并把缓存清理一次。</p>
</article>
<footer>版权所有 © 合成示例</footer>
</body>
</html>
"""


class HashEmbedder:
    """确定性 512 维词袋假 embedding（与 test_ask.py 同口径），避免测试触发模型下载。"""

    model_name = "fake/hash-bge-512"
    dim = 512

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
def _clean_env(monkeypatch):
    """清掉 LLM/令牌/代理/摄入目录环境变量并注入假 embedder。"""
    for key in LLM_ENV_KEYS + ("MEMLAYERS_TOKEN", "MEMLAYERS_INGEST_DIR", "MEMLAYERS_INGEST_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    for key in PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())


def _snapshot(root: Path) -> dict[str, str]:
    """目录逐文件 sha256 快照，用于断言不落盘/不改写。"""
    if not root.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def _ingest_dir() -> Path:
    return _sandbox().parent / "ingest"


def _wait_task(task_id: str, timeout: float = 5.0) -> dict:
    """轮询 GET /ingest/{id} 直到后台任务离开 running（媒体档异步契约）。"""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/ingest/{task_id}").json()
        if last.get("status") != "running":
            return last
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 在 {timeout}s 内未完成：{last}")


def _auth() -> dict:
    return {"Authorization": f"Bearer {FAKE_TOKEN}"}


def _set_llm_env(monkeypatch) -> None:
    monkeypatch.setenv("MEMLAYERS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("MEMLAYERS_LLM_MODEL", "fake-model")
    monkeypatch.setenv("MEMLAYERS_LLM_API_KEY", FAKE_LLM_KEY)


def _fake_llm(reply):
    """构造 chat_completion 替身；reply 为字符串或要抛出的异常。"""
    calls: list[list[dict]] = []

    def caller(cfg, messages):
        calls.append(messages)
        if isinstance(reply, Exception):
            raise reply
        return reply

    caller.calls = calls
    return caller


@contextmanager
def _local_site(routes: dict):
    """启动本地合成网页服务：routes[path] = (status, content_type, body_bytes)。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            route = routes.get(self.path.split("?")[0])
            if route is None:
                self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                body = b"<html><body>not found</body></html>"
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            status, ctype, body = route
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.routes = routes
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------- 1. 建任务：摘录式降级 + 默认不落盘 ----------


def test_text_ingest_extractive_creates_pending_without_writing():
    before_source = _snapshot(SAMPLE_VAULT)
    r = client.post("/ingest", json={"text": PORT_TEXT})
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["status"] == "pending"
    assert task["execution"] == "sync"
    assert task["id"].startswith("ing-") and len(task["id"]) == 16
    source = task["source"]
    assert source["type"] == "text" and source["url"] is None
    draft = task["draft"]
    assert draft["mode"] == "extractive"
    assert draft["degraded"] is True
    assert draft["degrade_reason"] == "no_llm_config"
    assert draft["degrade_detail"] is None
    assert draft["points"] and draft["points"][0].startswith("本地模型服务端口改为 9999")
    assert "来源：用户提供的文本" in draft["content"]
    assert draft["suggested_layer"] in ("L0", "L1", "L2", "L3")
    assert draft["source"]["type"] == "text"
    assert task["approval"] is None and task["discard"] is None

    # 任务 JSON 存沙盒同级 ingest/ 目录，不进源 vault
    task_file = _ingest_dir() / f"{task['id']}.json"
    assert task_file.is_file()
    assert not (_sandbox() / "ingest").exists()
    assert task_file.parent == _sandbox().parent / "ingest"

    # 默认不落盘：沙盒仍是源副本、sample-vault 零改动、条目数不变
    assert client.get("/memories").json()["count"] == 14
    assert _snapshot(SAMPLE_VAULT) == before_source
    sandbox_snapshot = {k: v for k, v in _snapshot(_sandbox()).items() if k != ".memlayers-source"}
    assert sandbox_snapshot == before_source

    # GET 详情 / 列表
    detail = client.get(f"/ingest/{task['id']}").json()
    assert detail["id"] == task["id"]
    assert detail["draft"] == draft
    assert detail["precheck"] == task["precheck"]
    listing = client.get("/ingest", params={"status": "pending"}).json()
    assert listing["status"] == "pending"
    assert listing["count"] == 1
    item = listing["items"][0]
    assert item["id"] == task["id"]
    assert item["status"] == "pending"
    assert item["mode"] == "extractive"
    assert item["similar_count"] == len(task["precheck"]["similar"])
    assert item["conflict_count"] == len(task["precheck"]["conflicts"])
    assert item["written_path"] is None
    assert client.get("/ingest").json()["count"] == 1


def test_input_validation_requires_exactly_one_source():
    r = client.post("/ingest", json={})
    assert r.status_code == 400
    assert "至少提供一个" in r.json()["detail"]
    r = client.post("/ingest", json={"url": "http://127.0.0.1:9/a", "text": PORT_TEXT})
    assert r.status_code == 400
    assert "二选一" in r.json()["detail"]
    r = client.post("/ingest", json={"text": "   "})
    assert r.status_code == 400
    assert client.get("/ingest").json()["count"] == 0


# ---------- 2. 提炼：LLM 模式 / 失败降级 / 密钥不回显 ----------


def test_llm_mode_parses_candidate_json(monkeypatch):
    _set_llm_env(monkeypatch)
    reply = (
        "```json\n"
        + json.dumps(
            {
                "title": "本地模型端口迁移",
                "points": ["本地模型服务端口改为 9999", "客户端需要更新连接地址", "迁移后重启服务"],
                "suggested_layer": "L1",
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    fake = _fake_llm(reply)
    monkeypatch.setattr(ingest, "chat_completion", fake)
    r = client.post("/ingest", json={"text": PORT_TEXT})
    assert r.status_code == 200, r.text
    task = r.json()
    draft = task["draft"]
    assert draft["mode"] == "llm"
    assert draft["degraded"] is False
    assert draft["degrade_reason"] is None
    assert draft["title"] == "本地模型端口迁移"
    assert draft["points"] == ["本地模型服务端口改为 9999", "客户端需要更新连接地址", "迁移后重启服务"]
    assert draft["suggested_layer"] == "L1"
    assert "本地模型服务端口改为 9999" in draft["content"]
    assert "来源：用户提供的文本" in draft["content"]
    assert task["title"] == "本地模型端口迁移"
    # 发给 LLM 的 prompt 含素材与 JSON 口径，不回显密钥
    assert len(fake.calls) == 1
    sent = json.dumps(fake.calls[0], ensure_ascii=False)
    assert "本地模型服务端口改为 9999" in sent
    assert "第二段：迁移完成后重启服务" in sent
    assert "suggested_layer" in sent
    assert FAKE_LLM_KEY not in json.dumps(task, ensure_ascii=False)
    assert FAKE_LLM_KEY not in sent


def test_llm_title_hint_overrides_llm_title(monkeypatch):
    _set_llm_env(monkeypatch)
    reply = json.dumps(
        {"title": "模型标题", "points": ["要点一", "要点二"], "suggested_layer": "L2"},
        ensure_ascii=False,
    )
    monkeypatch.setattr(ingest, "chat_completion", _fake_llm(reply))
    task = client.post("/ingest", json={"text": PORT_TEXT, "title": "我给的标题"}).json()
    assert task["draft"]["title"] == "我给的标题"
    assert task["draft"]["suggested_layer"] == "L2"


def test_llm_bad_json_degrades_to_extractive(monkeypatch):
    _set_llm_env(monkeypatch)
    monkeypatch.setattr(ingest, "chat_completion", _fake_llm("这不是 JSON，只是一段话"))
    task = client.post("/ingest", json={"text": PORT_TEXT}).json()
    draft = task["draft"]
    assert draft["mode"] == "extractive"
    assert draft["degraded"] is True
    assert draft["degrade_reason"] == "llm_parse_error"
    assert draft["degrade_detail"]
    assert draft["points"][0].startswith("本地模型服务端口改为 9999")


def test_llm_failure_degrades_and_never_echoes_key(monkeypatch):
    _set_llm_env(monkeypatch)
    boom = RuntimeError(f"upstream 401 with key {FAKE_LLM_KEY}")
    monkeypatch.setattr(ingest, "chat_completion", _fake_llm(boom))
    task = client.post("/ingest", json={"text": PORT_TEXT}).json()
    draft = task["draft"]
    assert draft["mode"] == "extractive"
    assert draft["degrade_reason"] == "llm_error"
    assert "***" in draft["degrade_detail"]
    dumped = json.dumps(task, ensure_ascii=False)
    assert FAKE_LLM_KEY not in dumped
    # 任务文件里同样不落密钥
    stored = (_ingest_dir() / f"{task['id']}.json").read_text(encoding="utf-8")
    assert FAKE_LLM_KEY not in stored


def test_llm_invalid_suggested_layer_falls_back_to_rule(monkeypatch):
    _set_llm_env(monkeypatch)
    reply = json.dumps({"title": "端口迁移", "points": ["本地模型服务端口改为 9999"], "suggested_layer": "L9"})
    monkeypatch.setattr(ingest, "chat_completion", _fake_llm(reply))
    task = client.post("/ingest", json={"text": PORT_TEXT}).json()
    assert task["draft"]["mode"] == "llm"
    assert task["draft"]["suggested_layer"] in ("L0", "L1", "L2", "L3")
    assert task["draft"]["suggested_layer"] != "L9"


# ---------- 3. URL 抓取：本地合成 HTML 抽正文 + 失败明确报错 ----------


def test_url_ingest_extracts_article_from_local_html():
    routes = {"/article": (200, "text/html; charset=utf-8", HTML_FIXTURE.encode("utf-8"))}
    with _local_site(routes) as base:
        r = client.post("/ingest", json={"url": f"{base}/article"})
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["source"]["type"] == "url"
    assert task["source"]["url"].endswith("/article")
    assert task["source"]["final_url"].endswith("/article")
    assert task["source"]["content_type"] == "text/html"
    chapter_title = task["draft"]["title"]
    assert chapter_title == "本地模型服务迁移说明"
    content = task["draft"]["content"]
    assert "9999 端口" in content
    assert f"来源：{task['source']['url']}" in content
    assert "脚本内容不应出现" not in content
    assert "关于我们" not in content
    assert "版权所有" not in content
    assert task["draft"]["mode"] == "extractive"


def test_url_ingest_plain_text_response():
    routes = {"/note.txt": (200, "text/plain; charset=utf-8", "纯文本素材第一行\n第二行内容".encode("utf-8"))}
    with _local_site(routes) as base:
        task = client.post("/ingest", json={"url": f"{base}/note.txt"}).json()
    assert task["source"]["content_type"] == "text/plain"
    assert "纯文本素材第一行" in task["draft"]["content"]


def test_url_fetch_failures_are_explicit_with_hints():
    routes = {
        "/audio": (200, "audio/mpeg", b"ID3fake"),
        "/empty": (200, "text/html; charset=utf-8", b"<html><body><script>var a=1;</script></body></html>"),
    }
    with _local_site(routes) as base:
        # 非法协议
        r = client.post("/ingest", json={"url": "ftp://127.0.0.1/x"})
        assert r.status_code == 400
        assert "只支持 http/https" in r.json()["detail"]
        assert "text 模式" in r.json()["detail"]
        # 音视频流：M14 转媒体流水线（异步 running），失败留 failed 任务（error 带 stage/code/hint）
        r = client.post("/ingest", json={"url": f"{base}/audio"})
        assert r.status_code == 200, r.text
        accepted = r.json()
        assert accepted["status"] == "running" and accepted["execution"] == "async"
        assert accepted["id"].startswith("ing-")
        failed_task = _wait_task(accepted["id"])
        assert failed_task["status"] == "failed"
        detail = failed_task["error"]
        assert isinstance(detail, dict)
        assert detail["stage"] in ("download", "audio_extract")
        assert "text 模式" in detail["hint"] and "media_file" in detail["hint"]
        assert failed_task["error"]["stage"] == detail["stage"]
        assert failed_task["stages"] and failed_task["draft"] is None
        # HTTP 404
        r = client.post("/ingest", json={"url": f"{base}/missing"})
        assert r.status_code == 502
        assert "HTTP 404" in r.json()["detail"]
        assert "降级建议" in r.json()["detail"]
        # 无正文
        r = client.post("/ingest", json={"url": f"{base}/empty"})
        assert r.status_code == 422
        assert "没抽到正文" in r.json()["detail"]
        assert "text 模式" in r.json()["detail"]
    # 网络不可达
    port = _free_port()
    r = client.post("/ingest", json={"url": f"http://127.0.0.1:{port}/x"})
    assert r.status_code == 502
    assert "抓取失败" in r.json()["detail"] and "降级建议" in r.json()["detail"]
    # 网页侧失败不建任务：只剩上面那条媒体 failed 任务，pending 为 0
    assert client.get("/ingest", params={"status": "pending"}).json()["count"] == 0
    assert client.get("/ingest", params={"status": "failed"}).json()["count"] == 1


def test_extract_html_prefers_article_over_body_noise():
    html = (
        "<html><head><title>站点标题</title></head><body>"
        "<div>侧栏杂乱文字" + "啊" * 20 + "</div>"
        "<article><h1>正文大标题</h1>"
        "<p>" + "这是正文第一段，包含关键事实。" * 8 + "</p>"
        "<p>这是正文第二段。</p></article></body></html>"
    )
    page = ingest.extract_html(html)
    assert page["h1"] == "正文大标题"
    assert "这是正文第一段" in page["text"]
    assert "侧栏杂乱文字" not in page["text"]
    assert page["title"] == "站点标题"


# ---------- 4. 预检：similar + conflict 只标注不拦截 ----------


def test_precheck_marks_similar_and_conflict_candidate():
    task = client.post("/ingest", json={"text": "本地模型服务端口改为 9999，调用地址见服务配置。"}).json()
    pre = task["precheck"]
    assert pre["ran"] is True
    assert pre["mode"] == "hybrid"
    assert pre["similar_min_score"] == ingest.SIMILAR_MIN_SCORE
    sim_paths = [s["path"] for s in pre["similar"]]
    assert "memory/facts/local-model-port.md" in sim_paths
    top = pre["similar"][0]
    assert set(top) >= {"path", "score", "layer", "snippet"}
    assert top["score"] >= ingest.SIMILAR_MIN_SCORE
    # 分数降序
    assert [s["score"] for s in pre["similar"]] == sorted(
        [s["score"] for s in pre["similar"]], reverse=True
    )
    conflicts = {c["path"]: c for c in pre["conflicts"]}
    assert "memory/facts/local-model-port.md" in conflicts
    c = conflicts["memory/facts/local-model-port.md"]
    assert c["topic"] == "port"
    assert "9999" in c["candidate_values"]
    assert "8080" in c["existing_values"]
    assert "9999" in c["new_values"]
    assert "仅标注不拦截" in c["note"]
    # 只标注不拦截：approve 照常落盘
    r = client.post(f"/ingest/{task['id']}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"


def test_precheck_no_similar_for_unrelated_text():
    task = client.post("/ingest", json={"text": PLAIN_TEXT}).json()
    pre = task["precheck"]
    assert pre["ran"] is True
    assert pre["similar"] == []
    assert pre["conflicts"] == []
    assert pre["note"] == "未发现相似条目"


def test_precheck_degrades_when_embedder_unavailable(monkeypatch):
    def boom():
        raise RuntimeError("embedding model unavailable")

    monkeypatch.setattr(embedding, "make_embedder", boom)
    r = client.post("/ingest", json={"text": PORT_TEXT})
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["status"] == "pending"
    pre = task["precheck"]
    assert pre["ran"] is False
    assert pre["similar"] == [] and pre["conflicts"] == []
    assert "预检未完成" in pre["note"]
    assert "仅提示不拦截" in pre["note"]


# ---------- 5. approve 落盘 / discard / 状态机 ----------


def test_approve_writes_sandbox_via_feed_and_keeps_source_untouched():
    client.post("/sandbox/reset")
    before_source = _snapshot(SAMPLE_VAULT)
    task = client.post("/ingest", json={"text": PORT_TEXT}).json()
    before_sandbox = _snapshot(_sandbox())

    r = client.post(f"/ingest/{task['id']}/approve")
    assert r.status_code == 200, r.text
    approved = r.json()
    assert approved["status"] == "approved"
    feed = approved["approval"]["feed"]
    assert feed["applied"] is True
    assert feed["apply_requested"] is True
    written = approved["approval"]["written_path"]
    assert written == feed["written_path"]
    assert written.startswith("memory/facts/") and written.endswith(".md")
    target = _sandbox() / written
    assert target.is_file()
    body = target.read_text(encoding="utf-8")
    assert "本地模型服务端口改为 9999" in body
    assert task["draft"]["points"][0] in body
    # 沙盒多出一篇，源 sample-vault 零改动
    after_sandbox = _snapshot(_sandbox())
    assert len(after_sandbox) == len(before_sandbox) + 1
    assert _snapshot(SAMPLE_VAULT) == before_source
    # 记忆接口能读到新条目（读沙盒）
    memories = client.get("/memories").json()
    assert memories["count"] == 15
    assert any(m["id"] == written for m in memories["items"])

    # 状态机：已 approve 不能再 approve / discard
    again = client.post(f"/ingest/{task['id']}/approve")
    assert again.status_code == 409
    assert "approved" in again.json()["detail"]
    disc = client.post(f"/ingest/{task['id']}/discard")
    assert disc.status_code == 409
    assert client.get("/ingest", params={"status": "pending"}).json()["count"] == 0
    approved_list = client.get("/ingest", params={"status": "approved"}).json()
    assert approved_list["count"] == 1
    assert approved_list["items"][0]["written_path"] == written


def test_discard_marks_task_and_writes_nothing():
    client.post("/sandbox/reset")
    before = _snapshot(_sandbox())
    task = client.post("/ingest", json={"text": PORT_TEXT}).json()
    r = client.post(f"/ingest/{task['id']}/discard")
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "discarded"
    assert got["discard"]["discarded_at"]
    assert got["approval"] is None
    assert _snapshot(_sandbox()) == before
    # 已 discard 不能再 approve / discard
    assert client.post(f"/ingest/{task['id']}/approve").status_code == 409
    assert client.post(f"/ingest/{task['id']}/discard").status_code == 409
    assert client.get("/ingest", params={"status": "discarded"}).json()["count"] == 1
    # 详情从磁盘读回，状态持久化
    assert client.get(f"/ingest/{task['id']}").json()["status"] == "discarded"


def test_approve_l0_full_returns_409_and_keeps_pending():
    client.post("/sandbox/reset")
    kernel = _sandbox() / "kernel" / "KERNEL.md"
    padding = "\n- " + "填充" * 1200 + "\n"
    kernel.write_text(kernel.read_text(encoding="utf-8") + padding, encoding="utf-8", newline="\n")
    task = client.post("/ingest", json={"text": "以后回答一律先给结论再给理由"}).json()
    assert task["draft"]["suggested_layer"] == "L0"
    r = client.post(f"/ingest/{task['id']}/approve")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "未落盘" in detail["message"]
    assert detail["feed"]["applied"] is False
    assert client.get(f"/ingest/{task['id']}").json()["status"] == "pending"


def test_approve_waits_for_write_lock():
    task = client.post("/ingest", json={"text": PORT_TEXT}).json()
    done = threading.Event()
    holder: dict = {}

    def worker():
        try:
            holder["resp"] = TestClient(app).post(f"/ingest/{task['id']}/approve")
        finally:
            done.set()

    before = _snapshot(_sandbox())
    with write_lock.WRITE_LOCK:
        t = threading.Thread(target=worker)
        t.start()
        assert not done.wait(0.5), "持锁期间 approve 不应完成"
        assert _snapshot(_sandbox()) == before, "持锁期间不应写沙盒"
    t.join(timeout=15)
    assert done.is_set()
    assert holder["resp"].status_code == 200
    assert holder["resp"].json()["status"] == "approved"


# ---------- 6. 路由细节与鉴权 ----------


def test_not_found_and_invalid_id_and_status_filter():
    assert client.get("/ingest/ing-000000000000").status_code == 404
    assert client.get("/ingest/not-an-id").status_code == 400
    assert client.post("/ingest/ing-000000000000/approve").status_code == 404
    assert client.post("/ingest/not-an-id/discard").status_code == 400
    assert client.get("/ingest", params={"status": "bogus"}).status_code == 422


def test_ingest_routes_require_bearer_when_token_set(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    assert client.get("/ingest").status_code == 401
    assert client.post("/ingest", json={"text": PORT_TEXT}).status_code == 401
    created = client.post("/ingest", json={"text": PORT_TEXT}, headers=_auth())
    assert created.status_code == 200, created.text
    tid = created.json()["id"]
    assert client.get(f"/ingest/{tid}").status_code == 401
    assert client.post(f"/ingest/{tid}/approve").status_code == 401
    assert client.post(f"/ingest/{tid}/discard").status_code == 401
    assert client.get("/ingest", headers=_auth()).status_code == 200
    assert client.get(f"/ingest/{tid}", headers=_auth()).status_code == 200
    assert client.post(f"/ingest/{tid}/approve", headers=_auth()).status_code == 200
    assert client.get("/health").status_code == 200


def test_ingest_endpoint_is_protected_prefix():
    from backend.app import _PROTECTED_PREFIXES, _is_protected_path

    assert "/ingest" in _PROTECTED_PREFIXES
    assert _is_protected_path("/ingest")
    assert _is_protected_path("/ingest/ing-0123456789ab/approve")


def test_ingest_uses_prebuilt_index_when_present():
    """已有索引时预检走增量刷新（不删库重来），结果与索引一致。"""
    client.post("/sandbox/reset")
    vault = _sandbox()
    db = vault.parent / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder())
    assert db.is_file()
    task = client.post("/ingest", json={"text": "本地模型服务端口改为 9999，调用地址见服务配置。"}).json()
    assert task["precheck"]["ran"] is True
    assert any(s["path"] == "memory/facts/local-model-port.md" for s in task["precheck"]["similar"])
    assert db.is_file()


def test_create_ingest_direct_returns_sync_task():
    """直接调用核心函数：不依赖 API 也能建任务（供后续异步/批处理复用）。"""
    client.get("/sandbox")
    task = ingest.create_ingest(text=PLAIN_TEXT, vault=_sandbox())
    assert task["status"] == "pending"
    assert task["execution"] == "sync"
    assert task["draft"]["mode"] == "extractive"
    assert (_ingest_dir() / f"{task['id']}.json").is_file()
    assert task["created_at"].endswith("+00:00")
    # 同步任务 updated_at 与 completed_at 同一秒量级（允许跨秒，不因预检耗时偶发失败）
    assert task["updated_at"].endswith("+00:00")
    from datetime import datetime

    delta = abs(
        (
            datetime.fromisoformat(task["updated_at"]) - datetime.fromisoformat(task["created_at"])
        ).total_seconds()
    )
    assert delta <= 5
