"""M15 测试：摄入 CLI 子命令 + MCP ingest 工具（仅写开关开时注册，不暴露 approve/discard）。

覆盖：
- CLI add（文本 / url 识别 / 建 pending 任务不落盘 / 源 vault 零改动）、抓取失败中文错误 + 退出码 1；
- CLI list（默认 pending、--status 过滤、空态文案）、show（要点/来源/预检/阶段耗时/回执）、
  approve（落沙盒 + 状态机）、discard（只改状态不写库）、错误中文提示（404/409/400）；
- CLI 真实模块入口 python -m backend.ingest_cli 可运行；
- MCP：ingest_url / list_pending 仅在 MEMLAYERS_MCP_WRITE=1 时注册（开关关仍是只读五件），
  工具列表不含 approve/discard 且描述写明「批准留给人」；ingest_url 建 pending 任务与 REST 同字段、
  失败转 ToolError 带降级提示；list_pending 与 REST GET /ingest?status=pending 一致。
"""

import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.client import Client

from backend import app as api
from backend import embedding, ingest
from backend.ingest_cli import main
from backend.mcp_server import create_server
from backend.tokenize import tokenize

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
READ_TOOLS = {"search_memories", "ask_memory", "list_layers", "get_memory", "freshness_report"}
INGEST_TOOLS = {"ingest_url", "list_pending"}
TASK_ID_RE = re.compile(r"ing-[0-9a-f]{12}")
LLM_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
)
POINTS_TEXT = (
    "一次性笔记：周三下午去图书馆还了三本书，顺便把借阅卡续期到下个月。"
)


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


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in LLM_ENV_KEYS + (
        "MEMLAYERS_TOKEN",
        "MEMLAYERS_INGEST_DIR",
        "MEMLAYERS_INGEST_TIMEOUT",
        "MEMLAYERS_MCP_WRITE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def _ingest_dir() -> Path:
    return _sandbox().parent / "ingest"


def _snapshot(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _fake_page(url: str) -> dict:
    return {
        "url": url,
        "final_url": url,
        "content_type": "text/html",
        "title": "示例文章标题",
        "text": "第一段：本地模型服务迁移说明，迁移后客户端需要更新连接地址。",
        "truncated": False,
    }


def _add(capsys, content: str, *extra: str):
    """跑一次 CLI add，返回 (退出码, stdout, stderr, task_id)。"""
    rc = main(["add", content, *extra])
    captured = capsys.readouterr()
    ids = TASK_ID_RE.findall(captured.out)
    return rc, captured.out, captured.err, (ids[0] if ids else None)


# ---------- 1. CLI：add / list / show / approve / discard ----------


def test_cli_add_text_creates_pending_task_without_writing_vault(capsys):
    api.get_layers()  # 先建沙盒，便于做零改动快照
    before = _snapshot(_sandbox())
    rc, out, err, task_id = _add(capsys, POINTS_TEXT)
    assert rc == 0, err
    assert task_id, out
    assert "已建任务" in out and "未落盘" in out
    assert "模式：extractive" in out

    task_file = _ingest_dir() / f"{task_id}.json"
    assert task_file.is_file()
    task = json.loads(task_file.read_text(encoding="utf-8"))
    assert task["status"] == "pending" and task["execution"] == "sync"
    assert task["source"]["type"] == "text"
    assert task["draft"]["mode"] == "extractive"  # 未配 LLM → 摘录式降级
    assert _snapshot(_sandbox()) == before  # 待审不落盘


def test_cli_add_detects_url_vs_text_and_uses_same_fetch_path(capsys, monkeypatch):
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return _fake_page(url)

    monkeypatch.setattr(ingest, "fetch_url", fake_fetch)

    rc, out, err, url_id = _add(capsys, "https://example.com/article")
    assert rc == 0, err
    assert calls == ["https://example.com/article"]
    url_task = json.loads((_ingest_dir() / f"{url_id}.json").read_text(encoding="utf-8"))
    assert url_task["source"]["type"] == "url"
    assert url_task["source"]["url"] == "https://example.com/article"

    rc, out, err, text_id = _add(capsys, POINTS_TEXT)
    assert rc == 0, err
    assert calls == ["https://example.com/article"]  # 文本不走抓取
    text_task = json.loads((_ingest_dir() / f"{text_id}.json").read_text(encoding="utf-8"))
    assert text_task["source"]["type"] == "text"


def test_cli_add_fetch_failure_prints_chinese_error_and_exit_1(capsys, monkeypatch):
    def boom(url, **kwargs):
        raise ingest.IngestError("抓取失败：HTTP 404。降级建议：检查链接是否可访问/网络是否通", 502)

    monkeypatch.setattr(ingest, "fetch_url", boom)
    rc = main(["add", "https://example.com/missing"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "错误（502）" in captured.err
    assert "抓取失败" in captured.err and "降级建议" in captured.err
    assert captured.out == ""


def test_cli_list_defaults_to_pending_and_supports_status_filter(capsys):
    rc = main(["list"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "没有 pending 任务" in out

    rc, _, err, task_id = _add(capsys, POINTS_TEXT, "--title", "CLI 列表条目")
    assert rc == 0, err

    rc = main(["list"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "pending 任务：1 条" in out
    assert task_id in out and "CLI 列表条目" in out
    assert "mode=extractive" in out and "相似 " in out and "冲突 " in out

    rc = main(["list", "--status", "approved"])
    out = capsys.readouterr().out
    assert rc == 0 and "没有 approved 任务" in out

    rc = main(["list", "--status", "all"])
    out = capsys.readouterr().out
    assert rc == 0 and "全部任务：1 条" in out


def test_cli_show_prints_points_source_precheck_stages_and_receipts(capsys):
    rc, _, err, task_id = _add(capsys, POINTS_TEXT, "--title", "CLI 详情条目")
    assert rc == 0, err

    rc = main(["show", task_id])
    out = capsys.readouterr().out
    assert rc == 0
    assert f"任务 {task_id}" in out
    assert "状态：pending · execution=sync" in out
    assert "标题：CLI 详情条目" in out
    assert "来源：text 用户提供的文本" in out
    assert "模式：extractive（降级：no_llm_config）" in out
    assert "要点（1）：" in out and POINTS_TEXT in out
    assert "预检：" in out
    assert "阶段耗时：" in out and "refine done" in out and "precheck done" in out

    # approve 后再 show：回执带写入路径
    assert main(["approve", task_id]) == 0
    capsys.readouterr()
    rc = main(["show", task_id])
    out = capsys.readouterr().out
    assert rc == 0 and "状态：approved" in out and "审批：已通过" in out and "写入 memory/" in out


def test_cli_approve_writes_sandbox_and_marks_approved(capsys):
    api.get_layers()
    before_count = api.get_memories(layer=None)["count"]
    rc, _, err, task_id = _add(
        capsys, "本地模型服务端口改为 9999，客户端需要同步更新连接地址。", "--title", "CLI 审批条目"
    )
    assert rc == 0, err
    before_files = _snapshot(_sandbox())
    sample_before = _snapshot(SAMPLE_VAULT)

    rc = main(["approve", task_id])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "已确认入库" in out and "→ memory/" in out and "仅沙盒副本" in out

    task = api.get_ingest_detail(task_id)
    assert task["status"] == "approved"
    written = task["approval"]["written_path"]
    assert (_sandbox() / written).is_file()
    assert api.get_memories(layer=None)["count"] == before_count + 1
    assert _snapshot(SAMPLE_VAULT) == sample_before  # 源样本目录零改动
    assert set(before_files) < set(_snapshot(_sandbox()))  # 沙盒新增了条目


def test_cli_discard_marks_discarded_and_keeps_vault_untouched(capsys):
    api.get_layers()
    rc, _, err, task_id = _add(capsys, POINTS_TEXT)
    assert rc == 0, err
    before = _snapshot(_sandbox())

    rc = main(["discard", task_id])
    out = capsys.readouterr().out
    assert rc == 0
    assert "已丢弃" in out and "discarded" in out
    assert api.get_ingest_detail(task_id)["status"] == "discarded"
    assert _snapshot(_sandbox()) == before


def test_cli_errors_are_chinese_and_nonzero(capsys):
    rc = main(["show", "ing-000000000000"])
    err = capsys.readouterr().err
    assert rc == 1 and "错误（404）" in err and "摄入任务不存在" in err

    rc = main(["show", "not-a-task-id"])
    err = capsys.readouterr().err
    assert rc == 1 and "错误（400）" in err and "摄入任务 id 非法" in err

    rc, _, _, task_id = _add(capsys, POINTS_TEXT)
    assert rc == 0
    assert main(["approve", task_id]) == 0
    capsys.readouterr()

    rc = main(["approve", task_id])
    err = capsys.readouterr().err
    assert rc == 1 and "错误（409）" in err and "仅 pending 可 approve" in err

    rc = main(["discard", task_id])
    err = capsys.readouterr().err
    assert rc == 1 and "错误（409）" in err and "仅 pending 可 discard" in err

    rc = main(["add", "   "])
    err = capsys.readouterr().err
    assert rc == 1 and "需要 url 或文本内容" in err


def test_cli_module_entrypoint_runs(tmp_path):
    """真实模块入口：python -m backend.ingest_cli list 可运行且中文输出。"""
    repo_root = Path(__file__).resolve().parent.parent
    env = {
        **os.environ,
        "MEMLAYERS_SANDBOX_DIR": str(tmp_path / "vault"),
        "MEMLAYERS_INGEST_DIR": str(tmp_path / "ingest"),
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "backend.ingest_cli", "list"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "没有 pending 任务" in proc.stdout


# ---------- 2. MCP：ingest_url / list_pending 仅写开关开时注册，且不暴露 approve ----------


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


def _list_names(srv) -> set[str]:
    async def runner():
        async with Client(srv) as c:
            return {t.name for t in (await c.list_tools()).tools}

    return asyncio.run(runner())


def _list_tools(srv) -> dict:
    async def runner():
        async with Client(srv) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    return asyncio.run(runner())


def test_mcp_ingest_tools_registered_only_when_write_switch_on():
    off = _list_names(create_server(False))
    assert off == READ_TOOLS
    assert not (off & INGEST_TOOLS)
    assert "ingest_url" not in off and "list_pending" not in off

    on = _list_names(create_server(True))
    assert on == (
        READ_TOOLS | {"feed_memory", "dream_preview", "dream_apply", "rebuild_index"} | INGEST_TOOLS
    )
    # 红线：不暴露 approve / discard
    assert not any(("approve" in name or "discard" in name) for name in on)


def test_mcp_ingest_tool_descriptions_say_approval_is_human():
    tools = _list_tools(create_server(True))
    ingest_desc = tools["ingest_url"].description or ""
    for kw in ("pending", "不写入记忆库", "不提供 approve", "人"):
        assert kw in ingest_desc, kw
    pending_desc = tools["list_pending"].description or ""
    for kw in ("pending", "GET /ingest?status=pending", "不提供 approve", "人"):
        assert kw in pending_desc, kw
    assert tools["ingest_url"].input_schema.get("required") == ["url"]
    assert tools["list_pending"].input_schema.get("properties", {}) == {}


def test_mcp_ingest_url_creates_pending_task_and_matches_rest(monkeypatch):
    api.get_layers()
    before = _snapshot(_sandbox())
    monkeypatch.setattr(ingest, "fetch_url", lambda url, **kw: _fake_page(url))
    srv = create_server(True)

    is_error, data = _call(srv, "ingest_url", {"url": "https://example.com/article"})
    assert is_error is False, data
    assert data["status"] == "pending" and data["execution"] == "sync"
    assert data["source"]["type"] == "url"
    assert data["draft"]["mode"] == "extractive"
    # 与 REST POST /ingest 同字段同口径（任务文件落 ingest 目录，不写记忆库）
    assert (_ingest_dir() / f"{data['id']}.json").is_file()
    assert _snapshot(_sandbox()) == before

    is_error, listed = _call(srv, "list_pending")
    assert is_error is False
    assert listed == api.get_ingest_list(status="pending")
    assert listed["status"] == "pending" and listed["count"] == 1
    summary = listed["items"][0]
    assert summary["id"] == data["id"]
    for key in ("title", "mode", "similar_count", "conflict_count", "duration_ms", "source_type"):
        assert key in summary


def test_mcp_ingest_url_failure_returns_tool_error_with_hint(monkeypatch):
    def boom(url, **kwargs):
        raise ingest.IngestError("抓取失败：HTTP 404。降级建议：检查链接是否可访问/网络是否通", 502)

    monkeypatch.setattr(ingest, "fetch_url", boom)
    srv = create_server(True)
    is_error, data = _call(srv, "ingest_url", {"url": "https://example.com/missing"})
    assert is_error is True
    assert "抓取失败" in str(data) and "降级建议" in str(data)
    # 抓取失败不建任务（仅媒体链路失败才留 failed 任务）
    assert api.get_ingest_list(status="pending")["count"] == 0


def test_mcp_list_pending_empty_when_no_tasks():
    srv = create_server(True)
    is_error, data = _call(srv, "list_pending")
    assert is_error is False
    assert data == {"status": "pending", "count": 0, "items": []}
