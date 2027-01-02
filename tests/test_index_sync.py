"""优化段4+5 测试：写后索引自动增量同步 + dirty 兜底 + MCP rebuild_index 工具开关。

覆盖：
- 写后立即可检索：REST /feed、/dream/apply、/ingest/{id}/approve（REST + CLI）、MCP
  feed_memory / dream_apply 写入成功后自动单文件增量同步（只重算受影响文件，含语义画像），
  不手动 POST /index/rebuild 即可检索到新内容；
- 增量失败 dirty 兜底：增量抛错不回滚写入（文件仍在、applied=true），返回 index_sync.status=dirty
  与明确 error/warning，并落 dirty 标记；下次检索前自动按标记路径刷新并清除标记；
  刷新仍失败时检索返回明确错误且保留标记，POST /index/rebuild 成功后清标记；
- 索引循环：update_index_files 只动指定路径（其余文件 hash 不变）、无变更时跳过、文件删除时清 chunk；
- MCP 工具开关：写开关关闭时仍只有五件只读工具（只读面不变），打开才多 rebuild_index，
  描述写明用途，调用与 REST /index/rebuild 同字段并清 dirty 标记。
"""

import asyncio
import hashlib
import json
import math
import os
import shutil
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp.client import Client

from backend import app as api
from backend import embedding
from backend.app import app
from backend.indexer import (
    connect,
    dirty_marker_path,
    index_path,
    mark_dirty,
    read_dirty_marker,
    rebuild_index,
    update_index_files,
)
from backend.ingest_cli import main as cli_main
from backend.mcp_server import create_server
from backend.tokenize import tokenize

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
READ_TOOLS = {"search_memories", "ask_memory", "list_layers", "get_memory", "freshness_report"}
OLD_ID = "kernel/KERNEL.md"
NEW_ID = "memory/facts/local-model-port.md"
LLM_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
    "MEMLAYERS_TOKEN",
    "MEMLAYERS_INGEST_DIR",
    "MEMLAYERS_INGEST_TIMEOUT",
    "MEMLAYERS_MCP_WRITE",
)
client = TestClient(app)


class HashEmbedder:
    """确定性 512 维词袋假 embedding（与其它测试同口径），避免触发模型下载。"""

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


class BoomEmbedder:
    """同模型名/维度但 embed 必炸：模拟增量更新失败（索引仍可兼容判断）。"""

    model_name = "fake/hash-bge-512"
    dim = 512

    def embed(self, texts):
        raise RuntimeError("embed boom")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def _ready() -> Path:
    """建沙盒 + 用假 embedding 建好默认索引。"""
    vault = api.get_vault_dir()
    db = index_path()
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=date.today())
    return vault


def _call(srv, tool: str, arguments: dict | None = None):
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


def _tool_names(srv) -> set[str]:
    async def runner():
        async with Client(srv) as c:
            return {t.name for t in (await c.list_tools()).tools}

    return asyncio.run(runner())


def _paths_of_search(q: str, mode: str = "keyword") -> set[str]:
    r = client.get("/search", params={"q": q, "mode": mode})
    assert r.status_code == 200, r.text
    return {item["path"] for item in r.json()["results"]}


def _chunks_of(db: Path, rel_path: str) -> list[str]:
    conn = connect(db)
    try:
        return [row[0] for row in conn.execute("SELECT text FROM chunks WHERE path = ?", (rel_path,))]
    finally:
        conn.close()


def _profile_row(db: Path, rel_path: str):
    conn = connect(db)
    try:
        return conn.execute(
            "SELECT path, title, title_tokens, keywords, profile_version FROM semantic_profiles"
            " WHERE path = ?",
            (rel_path,),
        ).fetchone()
    finally:
        conn.close()


def _file_rows(db: Path) -> dict[str, str]:
    conn = connect(db)
    try:
        return dict(conn.execute("SELECT path, file_hash FROM files").fetchall())
    finally:
        conn.close()


# ---------- 1. 写后立即可检索（REST / MCP / CLI 三入口） ----------


def test_rest_feed_apply_syncs_single_file_and_is_searchable_immediately():
    _ready()
    db = index_path()
    before_hashes = _file_rows(db)
    assert len(before_hashes) == 14

    content = "我的猫名字叫团子，最喜欢趴在窗台晒太阳。"
    r = client.post("/feed", json={"content": content, "title": "猫咪团子", "apply": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["applied"] is True
    written = data["written_path"]
    assert written.startswith("memory/facts/")
    sync = data["index_sync"]
    assert sync["status"] == "updated"
    assert sync["full_rebuild"] is False
    assert sync["rebuilt_files"] == 1
    assert sync["skipped_files"] == 0
    assert sync["changed_paths"] == [written]
    assert sync["paths"] == [written]
    # 不手动 rebuild，检索立刻命中新内容
    assert written in _paths_of_search("团子")
    # 只重算受影响文件：其它 14 个文件 hash 原样保留、新文件进 idx
    after_hashes = _file_rows(db)
    assert len(after_hashes) == 15
    for path, digest in before_hashes.items():
        assert after_hashes[path] == digest
    assert written in after_hashes
    # 语义画像同步落库
    row = _profile_row(db, written)
    assert row is not None and row[4] == "1"
    assert row[1]  # 标题非空
    # 新 chunk 已写入且两路一致
    assert _chunks_of(db, written)
    assert not dirty_marker_path(db).exists()


def test_rest_dream_apply_resyncs_changed_file_and_search_sees_new_value():
    _ready()
    db = index_path()
    # 改写前：旧端口 11434 命中 KERNEL
    assert OLD_ID in _paths_of_search("11434")
    assert "11434" in "\n".join(_chunks_of(db, OLD_ID))

    r = client.post("/dream/apply", json={})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["applied"] is True
    sync = data["index_sync"]
    assert sync["status"] == "updated"
    assert sync["rebuilt_files"] == 1
    assert sync["changed_paths"] == [OLD_ID]
    # 生效后旧值不再出现、新值 8080 命中同一文件，语义画像仍在
    assert "11434" not in "\n".join(_chunks_of(db, OLD_ID))
    assert "8080" in "\n".join(_chunks_of(db, OLD_ID))
    assert OLD_ID in _paths_of_search("8080")
    assert _profile_row(db, OLD_ID) is not None


def test_rest_ingest_approve_syncs_index_and_is_searchable():
    _ready()
    created = client.post("/ingest", json={"text": "蓝色笔记本放在书房抽屉里。"})
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    approved = client.post(f"/ingest/{task_id}/approve")
    assert approved.status_code == 200, approved.text
    task = approved.json()
    written = task["approval"]["written_path"]
    sync = task["approval"]["feed"]["index_sync"]
    assert sync["status"] == "updated"
    assert sync["changed_paths"] == [written]
    assert written in _paths_of_search("蓝色笔记本")


def test_cli_ingest_approve_syncs_index_and_prints_result(capsys):
    _ready()
    created = client.post("/ingest", json={"text": "周三下午去图书馆还了三本书。"}).json()
    rc = cli_main(["approve", created["id"]])
    out = capsys.readouterr().out
    assert rc == 0
    assert "已确认入库" in out
    assert "索引：已增量同步" in out
    written = created.get("draft", {}).get("title") or ""
    assert written  # CLI 输出走同一审批核心；下面用检索确认写入路径可见
    assert "周三" in json.dumps(
        client.get("/search", params={"q": "图书馆还书", "mode": "keyword"}).json(),
        ensure_ascii=False,
    )


def test_mcp_feed_memory_and_dream_apply_sync_index():
    _ready()
    srv = create_server(True)
    is_error, fed = _call(
        srv, "feed_memory", {"text": "薄荷盆栽放在阳台第二层架子上。", "title": "薄荷盆栽"}
    )
    assert is_error is False
    assert fed["applied"] is True
    assert fed["index_sync"]["status"] == "updated"
    written = fed["written_path"]
    is_error, searched = _call(srv, "search_memories", {"query": "薄荷盆栽", "mode": "keyword"})
    assert is_error is False
    assert written in {item["path"] for item in searched["results"]}

    # MCP dream_apply：preview → apply，写后同样同步索引
    is_error, preview = _call(srv, "dream_preview", {})
    assert is_error is False
    is_error, applied = _call(srv, "dream_apply", {"expected": preview["fingerprint"]})
    assert is_error is False
    assert applied["applied"] is True
    assert applied["index_sync"]["status"] == "updated"
    assert applied["index_sync"]["changed_paths"] == [OLD_ID]
    is_error, searched = _call(srv, "search_memories", {"query": "8080", "mode": "keyword"})
    assert is_error is False
    assert OLD_ID in {item["path"] for item in searched["results"]}


# ---------- 2. 增量失败 dirty 兜底 ----------


def test_incremental_failure_keeps_write_marks_dirty_and_search_auto_refreshes(monkeypatch):
    _ready()
    db = index_path()
    monkeypatch.setattr(embedding, "make_embedder", lambda: BoomEmbedder())

    content = "新买的路由器放在客厅电视柜下面。"
    r = client.post("/feed", json={"content": content, "title": "路由器位置", "apply": True})
    assert r.status_code == 200, r.text
    data = r.json()
    # 写入不回滚：文件在、applied=true
    assert data["applied"] is True
    written = data["written_path"]
    assert (_sandbox() / written).is_file()
    sync = data["index_sync"]
    assert sync["status"] == "dirty"
    assert "embed boom" in sync["error"]
    assert any("索引增量更新失败" in w and "dirty" in w for w in data["warnings"])
    # dirty 标记落盘，索引此时仍是旧内容（没被半写）
    marker = read_dirty_marker(db)
    assert marker is not None
    assert marker["paths"] == [written]
    assert "embed boom" in marker["error"]
    assert dirty_marker_path(db).is_file()
    assert _chunks_of(db, written) == []

    # 修复 embedder 后，检索前自动按标记路径刷新并清标记
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    assert written in _paths_of_search("路由器")
    assert not dirty_marker_path(db).exists()
    assert read_dirty_marker(db) is None
    assert _chunks_of(db, written)


def test_dirty_refresh_failure_returns_clear_error_then_manual_rebuild_recovers(monkeypatch):
    _ready()
    db = index_path()
    monkeypatch.setattr(embedding, "make_embedder", lambda: BoomEmbedder())
    r = client.post("/feed", json={"content": "楼下咖啡店周三休息。", "title": "咖啡店", "apply": True})
    assert r.status_code == 200
    written = r.json()["written_path"]
    assert read_dirty_marker(db) is not None

    # 检索前自动刷新仍失败：明确报错、标记保留、不返回陈旧结果
    r = client.get("/search", params={"q": "咖啡店", "mode": "keyword"})
    assert r.status_code == 400
    assert "dirty" in r.json()["detail"]
    assert "自动刷新仍失败" in r.json()["detail"]
    assert read_dirty_marker(db)["paths"] == [written]

    # MCP search 同样明确报错（ToolError 文本透出）
    monkeypatch.setenv("MEMLAYERS_MCP_WRITE", "1")
    is_error, payload = _call(create_server(False), "search_memories", {"query": "咖啡店"})
    assert is_error is True
    assert "自动刷新仍失败" in str(payload)
    assert read_dirty_marker(db) is not None

    # 修复后手动 POST /index/rebuild：清 dirty 标记，检索恢复且命中新内容
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    rebuilt = client.post("/index/rebuild")
    assert rebuilt.status_code == 200, rebuilt.text
    assert not dirty_marker_path(db).exists()
    assert written in _paths_of_search("咖啡店")


# ---------- 3. 单文件增量索引单元行为 ----------


def test_update_index_files_only_touches_target_and_handles_removal(tmp_path):
    vault = tmp_path / "vault"
    shutil.copytree(SAMPLE_VAULT, vault)
    db = tmp_path / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=date(2027, 1, 3))
    before = _file_rows(db)
    assert len(before) == 14

    target = "memory/facts/local-model-port.md"
    src = vault / target
    src.write_text(
        src.read_text(encoding="utf-8").replace("8080", "9090"), encoding="utf-8", newline="\n"
    )
    res = update_index_files(vault, [target], db_path=db, embedder=HashEmbedder())
    assert res.full_rebuild is False
    assert res.rebuilt_files == 1
    assert res.rebuilt_chunks > 0
    assert res.changed_paths == [target]
    assert res.file_count == 14
    after = _file_rows(db)
    assert after[target] != before[target]
    for path, digest in before.items():
        if path != target:
            assert after[path] == digest
    assert "9090" in "\n".join(_chunks_of(db, target))
    assert _profile_row(db, target) is not None

    # 再跑同路径无变更：跳过不重算
    again = update_index_files(vault, [target], db_path=db, embedder=HashEmbedder())
    assert again.rebuilt_files == 0
    assert again.skipped_files == 1
    assert again.changed_paths == []

    # 删除文件后对同路径增量：清 chunks / files / 语义画像，总数减一
    src.unlink()
    removed = update_index_files(vault, [target], db_path=db, embedder=HashEmbedder())
    assert removed.removed_paths == [target]
    assert removed.file_count == 13
    assert _chunks_of(db, target) == []
    assert _profile_row(db, target) is None
    assert target not in _file_rows(db)


# ---------- 4. MCP 工具开关：rebuild_index 仅在写开关下注册 ----------


def test_mcp_rebuild_index_tool_only_when_write_enabled():
    off = create_server(False)
    assert _tool_names(off) == READ_TOOLS  # 只读面不变

    on = create_server(True)
    names = _tool_names(on)
    assert names - READ_TOOLS == {
        "feed_memory",
        "dream_preview",
        "dream_apply",
        "ingest_url",
        "list_pending",
        "rebuild_index",
    }

    async def runner():
        async with Client(on) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    tools = asyncio.run(runner())
    desc = tools["rebuild_index"].description or ""
    for kw in ("增量重建", "索引", "dirty", "不改写", "POST /index/rebuild"):
        assert kw in desc, kw
    assert tools["rebuild_index"].input_schema.get("properties", {}) == {}
    # 写模式 instructions 也写明自动同步与 rebuild_index 兜底
    assert "rebuild_index" in (on.instructions or "")
    assert "index_sync" in (on.instructions or "")
    # 只读模式 instructions 不夹带写工具说明
    assert "rebuild_index" not in (off.instructions or "")


def test_mcp_rebuild_index_tool_calls_rest_equivalent_and_clears_dirty():
    _ready()
    db = index_path()
    # 模拟外部改文件后留 dirty 标记：工具调用后清标记并返回与 REST 同字段
    mark_dirty(db, ["memory/facts/local-model-port.md"], "external edit")
    assert read_dirty_marker(db) is not None

    srv = create_server(True)
    is_error, data = _call(srv, "rebuild_index")
    assert is_error is False
    assert read_dirty_marker(db) is None
    for key in (
        "chunk_count",
        "file_count",
        "rebuilt_chunks",
        "rebuilt_files",
        "skipped_files",
        "removed_files",
        "embedding_model",
        "embedding_dim",
        "full_rebuild",
    ):
        assert key in data, key
    assert data["embedding_model"] == HashEmbedder.model_name

    # 与 REST POST /index/rebuild 同口径同字段（直接调用同一核心）
    rest = api.post_index_rebuild()
    assert set(rest) == set(data)
