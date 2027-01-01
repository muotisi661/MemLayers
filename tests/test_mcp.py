"""M10 段1 测试：只读 MCP server 五件工具（SDK in-memory Client）。

覆盖：
- 五件工具注册齐全，描述写明冲突以 preferred 为准、low_confidence 明确说不知道；
- search_memories：冲突题带 conflict_group/preferred，字段与 REST/run_search 一致；
- ask_memory：无依据题 low_confidence + 明确拒答（说不知道），冲突题带 preferred；
- list_layers / get_memory / freshness_report 结构与 REST 对应接口一致；
- 无索引时返回明确错误；导入模块 stdout 无输出（stdio 红线）。
"""

import asyncio
import hashlib
import json
import math
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from mcp import StdioServerParameters
from mcp.client import Client

from backend import app as api
from backend import embedding
from backend.indexer import index_path, rebuild_index
from backend.mcp_server import server
from backend.sandbox import ensure_sandbox
from backend.tokenize import tokenize

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
CONFLICT_Q = "本地端口到底是 11434 还是 8080？"
NO_EVIDENCE_Q = "林小满的银行卡号是多少？"
LLM_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
)


class HashEmbedder:
    """确定性 512 维词袋假 embedding（与 test_search/test_ask 同口径）。"""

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
def _clear_llm_env(monkeypatch):
    for key in LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def ready(monkeypatch):
    """建好沙盒与检索索引（假 embedding，摘录模式问答）。"""
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    vault = ensure_sandbox()
    rebuild_index(vault, db_path=index_path(), embedder=HashEmbedder(), today=date.today())
    return vault


def _call(tool: str, arguments: dict | None = None):
    """通过 SDK in-memory Client 调用工具，返回 (is_error, payload)。"""

    async def runner():
        async with Client(server) as client:
            return await client.call_tool(tool, arguments or {})

    result = asyncio.run(runner())
    text = result.content[0].text if result.content else ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = text
    return result.is_error, payload


def _list_tools():
    async def runner():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    return asyncio.run(runner())


def test_five_readonly_tools_and_descriptions():
    tools = {t.name: t for t in _list_tools()}
    assert set(tools) == {
        "search_memories",
        "ask_memory",
        "list_layers",
        "get_memory",
        "freshness_report",
    }
    search_desc = tools["search_memories"].description or ""
    assert "preferred" in search_desc and "为准" in search_desc
    ask_desc = tools["ask_memory"].description or ""
    assert "preferred" in ask_desc and "不知道" in ask_desc and "low_confidence" in ask_desc
    # 参数默认值：search_memories(query, k=5, mode="hybrid")
    props = tools["search_memories"].input_schema["properties"]
    assert props["k"]["default"] == 5
    assert props["mode"]["default"] == "hybrid"


def test_search_conflict_carries_preferred_consistent_with_rest(ready):
    is_error, data = _call("search_memories", {"query": CONFLICT_Q})
    assert is_error is False
    assert data["results"], "冲突题应命中两条端口记忆"
    by_path = {r["path"]: r for r in data["results"]}
    preferred = by_path["memory/facts/local-model-port.md"]
    old = by_path["kernel/KERNEL.md"]
    assert preferred["preferred"] is True
    assert old["preferred"] is False
    assert preferred["conflict_group"] == old["conflict_group"]
    # 保鲜与置信语义原样透传
    assert "freshness" in preferred and "freshness_factor" in preferred
    assert "low_confidence" in data
    # 与 REST /search 同源同字段
    rest = api.run_search(CONFLICT_Q)
    assert data == rest


def test_ask_no_evidence_refuses_with_unknown(ready):
    is_error, data = _call("ask_memory", {"question": NO_EVIDENCE_Q})
    assert is_error is False
    assert data["low_confidence"] is True
    assert data["refused"] is True
    assert data["mode"] == "extractive"
    assert "不知道" in data["answer"]
    assert "conflict" in data
    assert data == api.run_ask(NO_EVIDENCE_Q)


def test_ask_conflict_prefers_newer_entry(ready):
    is_error, data = _call("ask_memory", {"question": CONFLICT_Q})
    assert is_error is False
    assert data["conflict"]["detected"] is True
    group = data["conflict"]["groups"][0]
    assert group["preferred_path"] == "memory/facts/local-model-port.md"
    assert group["superseded_path"] == "kernel/KERNEL.md"


def test_list_layers_structure(ready):
    is_error, data = _call("list_layers")
    assert is_error is False
    assert data == api.get_layers()
    assert [layer["layer"] for layer in data["layers"]] == ["L0", "L1", "L2", "L3"]
    l0 = data["layers"][0]
    assert "limit" in l0 and "usage_rate" in l0 and len(l0["subitems"]) >= 1


def test_get_memory_detail_and_missing(ready):
    entry_id = "memory/facts/local-model-port.md"
    is_error, data = _call("get_memory", {"id": entry_id})
    assert is_error is False
    for key in ("id", "title", "tags", "verified", "freshness", "content", "path", "warnings"):
        assert key in data, key
    assert data["id"] == entry_id
    assert data["path"] == entry_id

    is_error, data = _call("get_memory", {"id": "memory/facts/not-exist.md"})
    assert is_error is True
    assert "记忆不存在" in str(data)


def test_freshness_report_structure(ready):
    is_error, data = _call("freshness_report")
    assert is_error is False
    assert data == api.get_freshness(at=None)
    assert data["at"] == date.today().isoformat()
    assert data["count"] == len(data["items"]) and data["count"] > 0
    for item in data["items"]:
        for key in ("id", "layer", "verified", "age_days", "freshness"):
            assert key in item, key


def test_search_without_index_reports_error():
    is_error, data = _call("search_memories", {"query": "端口"})
    assert is_error is True
    assert "索引尚未建立" in str(data)


def test_import_writes_nothing_to_stdout():
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-c", "import backend.mcp_server"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "", f"导入时 stdout 不得有输出：{proc.stdout!r}"


def test_stdio_entrypoint_serves_tools(tmp_path):
    """真实 stdio 子进程握手：python -m backend.mcp_server 可列出并调用工具。"""
    repo_root = Path(__file__).resolve().parent.parent
    env = {
        **os.environ,
        "MEMLAYERS_SANDBOX_DIR": str(tmp_path / "vault"),
        "PYTHONIOENCODING": "utf-8",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "backend.mcp_server"],
        cwd=str(repo_root),
        env=env,
    )

    async def runner():
        async with Client(params) as client:
            tools = await client.list_tools()
            names = {t.name for t in tools.tools}
            result = await client.call_tool("list_layers", {})

        return names, result

    names, result = asyncio.run(asyncio.wait_for(runner(), timeout=60))
    assert names == {
        "search_memories",
        "ask_memory",
        "list_layers",
        "get_memory",
        "freshness_report",
    }
    assert result.is_error is False
    payload = json.loads(result.content[0].text)
    assert [layer["layer"] for layer in payload["layers"]] == ["L0", "L1", "L2", "L3"]
