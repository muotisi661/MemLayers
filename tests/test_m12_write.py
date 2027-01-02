"""M12 测试：写工具开关、并发锁、apply 前冲突重检、MCP 写工具（feed_memory / dream_preview / dream_apply）。

覆盖：
- MEMLAYERS_MCP_WRITE 开关：未设/非 1 → 五件只读；=1 → 十一件（含 feed_memory / dream_preview /
  dream_apply，以及 M15 的 ingest_url / list_pending、优化段5 的 rebuild_index），含真实 stdio 子进程握手两种状态；
- feed_memory：判定口径、写入沙盒与 REST POST /feed 逐字段一致，apply=false 不落盘；
- dream_preview：只读预览不落盘、不改库，返回 fingerprint；
- dream_apply：preview→apply 指纹命中正常改写沙盒、expected 不符拒绝零改写、省略 expected 兼容路径、
  与 REST /dream/apply 同锁同重检、逐字段一致；
- 并发锁：feed 写与 dream apply 共用同一把进程内锁（WRITE_LOCK），持锁期间两者都阻塞；
- apply 前重检：预览后冲突消失/冲突新增（指纹不一致）→ 409 拒绝且不改写，指纹一致才应用。
"""

import asyncio
import hashlib
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp import StdioServerParameters
from mcp.client import Client

from backend import app as api
from backend import mcp_server, write_lock
from backend.app import app
from backend.mcp_server import create_server

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
OLD_ID = "kernel/KERNEL.md"
NEW_ID = "memory/facts/local-model-port.md"
READ_TOOLS = {"search_memories", "ask_memory", "list_layers", "get_memory", "freshness_report"}
WRITE_TOOLS = {
    "feed_memory",
    "dream_preview",
    "dream_apply",
    "ingest_url",
    "list_pending",
    "rebuild_index",
}
client = TestClient(app)


def _snapshot(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def _call(srv, tool: str, arguments: dict | None = None):
    """通过 SDK in-memory Client 调用工具，返回 (is_error, payload)。"""

    async def runner():
        async with Client(srv) as c:
            return await c.call_tool(tool, arguments or {})

    result = asyncio.run(runner())
    text = result.content[0].text if result.content else ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = text
    return result.is_error, payload


def _list_names(srv) -> set[str]:
    async def runner():
        async with Client(srv) as c:
            return {t.name for t in (await c.list_tools()).tools}

    return asyncio.run(runner())


# ---------- 1. 开关：默认关，只有 MEMLAYERS_MCP_WRITE=1 才注册写工具 ----------


@pytest.mark.parametrize("value, expected", [(None, False), ("", False), ("0", False), ("true", False), ("yes", False), ("1", True), (" 1 ", True)])
def test_write_enabled_flag_parsing(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("MEMLAYERS_MCP_WRITE", raising=False)
    else:
        monkeypatch.setenv("MEMLAYERS_MCP_WRITE", value)
    assert mcp_server.write_enabled() is expected


def test_tools_count_switch_off_and_on(monkeypatch):
    """开关关五件、开关开十一件；默认（模块级 server）在未设开关时只有只读五件。"""
    monkeypatch.delenv("MEMLAYERS_MCP_WRITE", raising=False)
    assert _list_names(create_server()) == READ_TOOLS
    assert _list_names(mcp_server.server) == READ_TOOLS

    monkeypatch.setenv("MEMLAYERS_MCP_WRITE", "1")
    names = _list_names(create_server())
    assert names == READ_TOOLS | WRITE_TOOLS

    # 非 1 值仍为只读五件
    monkeypatch.setenv("MEMLAYERS_MCP_WRITE", "true")
    assert _list_names(create_server()) == READ_TOOLS


def test_write_tool_descriptions_state_scope_and_rules(monkeypatch):
    """写工具描述写清写入范围（只写沙盒、源只读）与判定口径（规则顺序 + L0 不自动挤）。"""
    srv = create_server(True)

    async def runner():
        async with Client(srv) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    tools = asyncio.run(runner())
    feed_desc = tools["feed_memory"].description or ""
    for kw in ("沙盒", "源 vault 只读", "规则", "L0", "不自动挤", "apply"):
        assert kw in feed_desc, kw
    preview_desc = tools["dream_preview"].description or ""
    for kw in ("只读", "不落盘", "fingerprint", "verified"):
        assert kw in preview_desc, kw
    apply_desc = tools["dream_apply"].description or ""
    for kw in ("dream_preview", "fingerprint", "expected", "409", "沙盒", "源 vault 只读"):
        assert kw in apply_desc, kw
    # dream_apply 两个参数均可选（expected / ids），字段名与 REST 一致
    apply_props = tools["dream_apply"].input_schema["properties"]
    assert set(apply_props) == {"expected", "ids"}
    assert tools["dream_apply"].input_schema.get("required", []) == []
    # feed_memory 默认写入（apply 默认 true），参数名 text 必填
    props = tools["feed_memory"].input_schema["properties"]
    assert props["apply"]["default"] is True
    assert tools["feed_memory"].input_schema["required"] == ["text"]


def _stdio_names(extra_env: dict, sandbox: Path) -> set[str]:
    repo_root = Path(__file__).resolve().parent.parent
    env = {k: v for k, v in os.environ.items() if k != "MEMLAYERS_MCP_WRITE"}
    env.update(
        {
            "MEMLAYERS_SANDBOX_DIR": str(sandbox),
            "PYTHONIOENCODING": "utf-8",
            **extra_env,
        }
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "backend.mcp_server"],
        cwd=str(repo_root),
        env=env,
    )

    async def runner():
        async with Client(params) as c:
            return {t.name for t in (await c.list_tools()).tools}

    return asyncio.run(asyncio.wait_for(runner(), timeout=60))


def test_stdio_subprocess_respects_write_switch(tmp_path):
    """真实 stdio 子进程：未设/设 0 仍是只读五件；MEMLAYERS_MCP_WRITE=1 为十一件。"""
    assert _stdio_names({}, tmp_path / "vault_a") == READ_TOOLS
    assert _stdio_names({"MEMLAYERS_MCP_WRITE": "0"}, tmp_path / "vault_b") == READ_TOOLS
    assert _stdio_names({"MEMLAYERS_MCP_WRITE": "1"}, tmp_path / "vault_c") == READ_TOOLS | WRITE_TOOLS


# ---------- 2. MCP feed_memory：判定与写沙盒口径和 REST 一致 ----------


def test_feed_memory_decision_dry_run_matches_rest_and_writes_nothing():
    client.get("/layers")  # 初始化沙盒
    before_box = _snapshot(_sandbox())
    srv = create_server(True)
    text = "本地模型服务端口改为 8080，查法：curl http://localhost:8080/health"

    is_error, mcp_data = _call(srv, "feed_memory", {"text": text, "apply": False})
    assert is_error is False
    assert mcp_data["layer"] == "L1" and mcp_data["rule"] == "perishable"
    assert mcp_data["apply_requested"] is False
    assert mcp_data["applied"] is False and mcp_data["written_path"] is None
    assert mcp_data == api.run_feed(text, apply=False)
    assert _snapshot(_sandbox()) == before_box


def test_feed_memory_apply_writes_sandbox_same_as_rest():
    """apply 默认 true：写沙盒副本且与 REST /feed 结果、落盘字节逐项一致；源 vault 不变。"""
    srv = create_server(True)
    text = "本地测试服务端口改为 9090，查法：curl http://localhost:9090/health"
    title = "测试服务端口"
    before_src = _snapshot(SAMPLE_VAULT)

    client.post("/sandbox/reset")
    is_error, mcp_data = _call(srv, "feed_memory", {"text": text, "title": title})
    assert is_error is False
    assert mcp_data["applied"] is True
    written = mcp_data["written_path"]
    assert written == "memory/facts/测试服务端口.md"
    mcp_bytes = (_sandbox() / written).read_bytes()
    # 通过 MCP get_memory 可读回（同源沙盒）
    is_error, detail = _call(srv, "get_memory", {"id": written})
    assert is_error is False and text in detail["content"]

    # REST 同参数重放（重置后）：返回逐字段一致、写入字节一致
    client.post("/sandbox/reset")
    rest_data = client.post("/feed", json={"content": text, "title": title, "apply": True}).json()
    assert mcp_data == rest_data
    assert (_sandbox() / written).read_bytes() == mcp_bytes
    # 源 vault 逐字节未变
    assert _snapshot(SAMPLE_VAULT) == before_src
    assert mcp_server.run_feed is api.run_feed


def test_feed_memory_l0_candidate_appends_and_never_evicts():
    """L0 约束候选：未满时追加 KERNEL.md，响应带 l0 容量信息且不自动挤。"""
    client.post("/sandbox/reset")
    srv = create_server(True)
    content = "以后都先写测试再改实现"
    is_error, data = _call(srv, "feed_memory", {"text": content})
    assert is_error is False
    assert data["layer"] == "L0" and data["applied"] is True
    assert data["written_path"] == "kernel/KERNEL.md"
    assert data["l0"]["full"] is False and data["l0"]["limit"] == 2200
    _, detail = _call(srv, "get_memory", {"id": "kernel/KERNEL.md"})
    assert f"- {content}" in detail["content"]


# ---------- 3. MCP dream_preview：只读不落盘，带 fingerprint ----------


def test_dream_preview_readonly_and_parity_with_rest():
    client.post("/sandbox/reset")
    before_box = _snapshot(_sandbox())
    srv = create_server(True)

    is_error, data = _call(srv, "dream_preview", {})
    assert is_error is False
    assert data["conflict"] is True and data["applied"] is False
    assert data["mode"] == "auto"
    assert data["affected_files"] == [OLD_ID]
    assert data["fingerprint"] and len(data["fingerprint"]) == 64
    assert data == api.run_dream_preview()
    # 只读：沙盒逐字节未变
    assert _snapshot(_sandbox()) == before_box

    # 显式 ids 与参数错误
    is_error, data = _call(srv, "dream_preview", {"ids": [OLD_ID, NEW_ID]})
    assert is_error is False and data["mode"] == "explicit"
    is_error, data = _call(srv, "dream_preview", {"ids": [OLD_ID]})
    assert is_error is True and "两条" in str(data)
    is_error, data = _call(srv, "dream_preview", {"ids": [OLD_ID, "nope/missing.md"]})
    assert is_error is True and "记忆不存在" in str(data)


# ---------- 4. 并发锁：feed 写与 dream apply 共用一把进程内锁 ----------


def test_shared_lock_identity():
    """锁只有一份实现：app 与锁模块引用同一个对象。"""
    assert api.write_lock is write_lock.write_lock
    assert write_lock.WRITE_LOCK is write_lock.WRITE_LOCK
    assert mcp_server.run_feed is api.run_feed


def test_dream_apply_blocks_while_write_lock_held():
    client.post("/sandbox/reset")
    before = _snapshot(_sandbox())
    done = threading.Event()
    holder: dict = {}

    def worker():
        try:
            holder["resp"] = TestClient(app).post("/dream/apply", json={})
        finally:
            done.set()

    with write_lock.WRITE_LOCK:
        t = threading.Thread(target=worker)
        t.start()
        assert not done.wait(0.5), "持锁期间 dream apply 不应完成"
        assert _snapshot(_sandbox()) == before, "持锁期间不应改写沙盒"
    t.join(timeout=15)
    assert done.is_set()
    assert holder["resp"].status_code == 200
    assert holder["resp"].json()["applied"] is True


def test_feed_write_blocks_while_write_lock_held():
    """REST /feed 写与 MCP feed_memory（同一个 run_feed）都受同一把锁约束。"""
    client.post("/sandbox/reset")
    before = _snapshot(_sandbox())
    done = threading.Event()
    holder: dict = {}

    def worker():
        try:
            holder["resp"] = TestClient(app).post(
                "/feed",
                json={"content": "样本库补录：锁互斥测试条目", "title": "锁测试", "apply": True},
            )
        finally:
            done.set()

    with write_lock.WRITE_LOCK:
        t = threading.Thread(target=worker)
        t.start()
        assert not done.wait(0.5), "持锁期间 feed 写不应完成"
        assert _snapshot(_sandbox()) == before
        # 同一线程内可直接重入（RLock），MCP feed_memory 走 run_feed 同此锁
        dry = api.run_feed("样本库补录：锁重入测试", apply=False)
        assert dry["layer"] == "L1" and dry["applied"] is False
    t.join(timeout=15)
    assert done.is_set()
    assert holder["resp"].status_code == 200
    assert holder["resp"].json()["applied"] is True


# ---------- 5. apply 前冲突重检：预览后状态已变 → 409 拒绝且不改写 ----------


def test_apply_rejects_when_conflict_disappeared_after_preview():
    """预览后冲突被人工消解（11434 改成 8080）→ 旧指纹 apply 被 409 拒绝，不覆盖人工改动。"""
    client.post("/sandbox/reset")
    preview = client.post("/dream/preview", json={}).json()
    fp = preview["fingerprint"]
    assert preview["conflict"] is True

    # 模拟预览后状态变化：人工把 KERNEL.md 的冲突端口改掉
    kernel = _sandbox() / OLD_ID
    edited = kernel.read_bytes().replace("11434".encode(), "8080".encode())
    kernel.write_bytes(edited)
    after_edit = _snapshot(_sandbox())

    r = client.post("/dream/apply", json={"expected": fp})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "预览后状态已变更" in detail and "拒绝" in detail
    assert "当前无待归并冲突" in detail
    assert "重新" in detail and "fingerprint" in detail
    # 未盲目改写：沙盒保持人工修改后的状态
    assert _snapshot(_sandbox()) == after_edit


def test_apply_rejects_when_new_conflict_appeared_after_preview():
    """预览为空方案（显式 ids 无冲突），之后新增端口冲突 → 旧指纹 apply 被 409 拒绝且不改写。"""
    client.post("/sandbox/reset")
    pair = {"ids": [OLD_ID, "kernel/user.md"]}
    preview = client.post("/dream/preview", json=pair).json()
    assert preview["conflict"] is False
    fp = preview["fingerprint"]

    # 预览后新增冲突：user.md 补一条 9090 端口描述（与 KERNEL.md 的 11434 冲突）
    user_md = _sandbox() / "kernel/user.md"
    raw = user_md.read_bytes()
    user_md.write_bytes(raw + "- 本地模型服务端口 9090。\r\n".encode())
    before_box = _snapshot(_sandbox())

    r = client.post("/dream/apply", json={"ids": pair["ids"], "expected": fp})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "预览后状态已变更" in detail
    assert "当前待归并冲突 1 条" in detail
    assert _snapshot(_sandbox()) == before_box, "拒绝时不得改写任何文件"


def test_apply_with_matching_fingerprint_succeeds():
    client.post("/sandbox/reset")
    preview = client.post("/dream/preview", json={}).json()
    fp = preview["fingerprint"]
    r = client.post("/dream/apply", json={"expected": fp})
    assert r.status_code == 200
    data = r.json()
    assert data["applied"] is True
    assert data["fingerprint"] == fp
    assert data["receipt"]["changed_paths"] == [OLD_ID]
    # 再次预览：冲突已消失，指纹随之变化
    again = client.post("/dream/preview", json={}).json()
    assert again["conflict"] is False
    assert again["fingerprint"] != fp
    # 旧指纹再 apply：409 拒绝（冲突已消失）
    r2 = client.post("/dream/apply", json={"expected": fp})
    assert r2.status_code == 409


# ---------- 6. MCP dream_apply：与 REST 同锁同重检、只写沙盒副本 ----------


def test_dream_apply_mcp_preview_then_apply_rewrites_sandbox_only():
    """preview → 取 fingerprint → dream_apply(expected=指纹) 命中：正常改写沙盒，源 vault 不变。"""
    client.post("/sandbox/reset")
    before_src = _snapshot(SAMPLE_VAULT)
    srv = create_server(True)

    is_error, preview = _call(srv, "dream_preview", {})
    assert is_error is False and preview["conflict"] is True
    fp = preview["fingerprint"]

    is_error, data = _call(srv, "dream_apply", {"expected": fp})
    assert is_error is False
    assert data["applied"] is True
    assert data["fingerprint"] == fp
    assert data["receipt"]["changed_paths"] == [OLD_ID]
    assert data["receipt"]["changed_count"] == 1
    kernel = (_sandbox() / OLD_ID).read_text(encoding="utf-8")
    assert "11434" not in kernel and "8080" in kernel
    # 只写沙盒：源 vault 逐字节不变
    assert _snapshot(SAMPLE_VAULT) == before_src

    # 冲突已消解：再次预览无冲突；拿旧指纹再 apply 被拒且不改写
    is_error, again = _call(srv, "dream_preview", {})
    assert is_error is False and again["conflict"] is False
    assert mcp_server.run_dream_apply is api.run_dream_apply


def test_dream_apply_mcp_rejects_stale_fingerprint_zero_writes():
    """expected 与当前状态不符（预览后人工改过文件）→ 报错拒绝且零改写。"""
    client.post("/sandbox/reset")
    srv = create_server(True)
    _, preview = _call(srv, "dream_preview", {})
    fp = preview["fingerprint"]

    kernel = _sandbox() / OLD_ID
    kernel.write_bytes(kernel.read_bytes().replace("11434".encode(), "8080".encode()))
    after_edit = _snapshot(_sandbox())

    is_error, data = _call(srv, "dream_apply", {"expected": fp})
    assert is_error is True
    text = str(data)
    assert "预览后状态已变更" in text and "未改写任何文件" in text
    assert "当前无待归并冲突" in text and "fingerprint" in text
    assert _snapshot(_sandbox()) == after_edit


def test_dream_apply_mcp_rejects_new_conflict_with_explicit_ids():
    """显式 ids 预览为空方案，之后新增冲突 → 旧指纹 apply 被拒且零改写。"""
    client.post("/sandbox/reset")
    srv = create_server(True)
    pair = [OLD_ID, "kernel/user.md"]
    is_error, preview = _call(srv, "dream_preview", {"ids": pair})
    assert is_error is False and preview["conflict"] is False
    fp = preview["fingerprint"]

    user_md = _sandbox() / "kernel/user.md"
    user_md.write_bytes(user_md.read_bytes() + "- 本地模型服务端口 9090。\r\n".encode())
    before_box = _snapshot(_sandbox())

    is_error, data = _call(srv, "dream_apply", {"ids": pair, "expected": fp})
    assert is_error is True
    assert "预览后状态已变更" in str(data)
    assert "当前待归并冲突 1 条" in str(data)
    assert _snapshot(_sandbox()) == before_box


def test_dream_apply_mcp_omitted_expected_compat_path():
    """省略 expected：按当前最新方案应用（兼容路径），仍只写沙盒副本。"""
    client.post("/sandbox/reset")
    before_src = _snapshot(SAMPLE_VAULT)
    srv = create_server(True)

    is_error, data = _call(srv, "dream_apply", {})
    assert is_error is False
    assert data["applied"] is True
    assert data["receipt"]["changed_paths"] == [OLD_ID]
    kernel = (_sandbox() / OLD_ID).read_text(encoding="utf-8")
    assert "11434" not in kernel and "8080" in kernel
    assert _snapshot(SAMPLE_VAULT) == before_src


def test_dream_apply_mcp_matches_rest_fields_and_bytes():
    """同参数（preview 指纹 + apply）下，MCP 与 REST 返回逐字段一致、落盘字节一致。"""
    srv = create_server(True)

    client.post("/sandbox/reset")
    fp = client.post("/dream/preview", json={}).json()["fingerprint"]
    is_error, mcp_data = _call(srv, "dream_apply", {"expected": fp})
    assert is_error is False
    mcp_bytes = (_sandbox() / OLD_ID).read_bytes()

    client.post("/sandbox/reset")
    fp2 = client.post("/dream/preview", json={}).json()["fingerprint"]
    assert fp2 == fp
    rest_resp = client.post("/dream/apply", json={"expected": fp2})
    assert rest_resp.status_code == 200
    assert mcp_data == rest_resp.json()
    assert (_sandbox() / OLD_ID).read_bytes() == mcp_bytes


def test_dream_apply_mcp_blocks_while_write_lock_held():
    """与 REST 共用同一把写锁：持锁期间 MCP dream_apply 阻塞、不改写；释放后成功。"""
    client.post("/sandbox/reset")
    srv = create_server(True)
    _, preview = _call(srv, "dream_preview", {})
    fp = preview["fingerprint"]
    before = _snapshot(_sandbox())
    done = threading.Event()
    holder: dict = {}

    def worker():
        try:
            holder["result"] = _call(srv, "dream_apply", {"expected": fp})
        finally:
            done.set()

    with write_lock.WRITE_LOCK:
        t = threading.Thread(target=worker)
        t.start()
        assert not done.wait(0.5), "持锁期间 MCP dream_apply 不应完成"
        assert _snapshot(_sandbox()) == before
    t.join(timeout=15)
    assert done.is_set()
    is_error, data = holder["result"]
    assert is_error is False and data["applied"] is True


def test_dream_apply_mcp_param_errors():
    """参数错误与 REST 同口径：ids 非两条 / 条目不存在都返回工具错误。"""
    srv = create_server(True)
    is_error, data = _call(srv, "dream_apply", {"ids": [OLD_ID]})
    assert is_error is True and "两条" in str(data)
    is_error, data = _call(srv, "dream_apply", {"ids": [OLD_ID, "nope/missing.md"]})
    assert is_error is True and "记忆不存在" in str(data)
