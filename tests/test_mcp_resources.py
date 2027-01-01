"""优化段3 测试：MCP 只读 resources（memlayers://layers、freshness、memory/{id}）。

覆盖：
- 三类资源默认注册（只读面），写开关关/开都注册且不影响资源列表；
- resources/list 给出两个静态资源 + 一个模板；read 内容与对应工具/REST 逐字段一致；
- freshness 语义带出：资源描述写明按当前日期现算，内容含 at/age_days/freshness；
- memory/{id} 支持直接斜杠路径与 URL 编码两种写法，不存在返回明确错误；
- 真实 stdio 子进程可列出并读取资源。
"""

import asyncio
import json
import os
import sys
from datetime import date
from pathlib import Path

from mcp import StdioServerParameters
from mcp.client import Client

from backend import app as api
from backend.mcp_server import create_server, server

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
MEMORY_ID = "memory/facts/local-model-port.md"
STATIC_URIS = {"memlayers://layers", "memlayers://freshness"}
TEMPLATE_URI = "memlayers://memory/{+id}"


def _list(srv):
    """列出资源与资源模板，返回 (resources, templates)。"""

    async def runner():
        async with Client(srv) as client:
            resources = (await client.list_resources()).resources
            templates = (await client.list_resource_templates()).resource_templates
            return resources, templates

    return asyncio.run(runner())


def _flatten_error(exc: BaseException) -> str:
    """把 SDK 的异常组（TaskGroup/ExceptionGroup）摊平成可读文本。"""
    if isinstance(exc, BaseExceptionGroup):
        return " | ".join(_flatten_error(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


def _read(srv, uri: str):
    """读取资源，返回 (是否报错, 解析后的 JSON 或错误文本)。"""

    async def runner():
        async with Client(srv) as client:
            return await client.read_resource(uri)

    try:
        result = asyncio.run(runner())
    except BaseException as exc:  # 资源不存在等由 SDK 以异常抛回
        return True, _flatten_error(exc)
    content = result.contents[0] if result.contents else None
    if content is None:
        return True, "空资源内容"
    text = getattr(content, "text", "")
    try:
        return False, json.loads(text)
    except json.JSONDecodeError:
        return False, text


def _call_tool(srv, tool: str, arguments: dict | None = None):
    async def runner():
        async with Client(srv) as client:
            return await client.call_tool(tool, arguments or {})

    result = asyncio.run(runner())
    text = result.content[0].text if result.content else ""
    return result.is_error, json.loads(text)


def test_resources_registered_by_default_and_write_switch_agnostic():
    for write in (False, True):
        srv = create_server(write=write)
        resources, templates = _list(srv)
        by_uri = {str(r.uri): r for r in resources}
        assert set(by_uri) == STATIC_URIS
        layer = by_uri["memlayers://layers"]
        fresh = by_uri["memlayers://freshness"]
        assert layer.mime_type == "application/json"
        assert fresh.mime_type == "application/json"
        assert "list_layers" in (layer.description or "") and "GET /layers" in (layer.description or "")
        assert "freshness_report" in (fresh.description or "")
        # 保鲜语义带出：描述写明按当前日期现算
        assert "当前日期" in (fresh.description or "") and "现算" in (fresh.description or "")
        # 模板资源：memory/{+id}
        assert [t.uri_template for t in templates] == [TEMPLATE_URI]
        tpl = templates[0]
        assert tpl.mime_type == "application/json"
        assert "当前日期" in (tpl.description or "") and "freshness" in (tpl.description or "")


def test_read_layers_and_freshness_match_tools():
    is_error, layers = _read(server, "memlayers://layers")
    assert is_error is False
    assert layers == api.get_layers()
    tool_error, tool_layers = _call_tool(server, "list_layers")
    assert tool_error is False
    assert layers == tool_layers

    is_error, fresh = _read(server, "memlayers://freshness")
    assert is_error is False
    assert fresh == api.get_freshness(at=None)
    tool_error, tool_fresh = _call_tool(server, "freshness_report")
    assert tool_error is False
    assert fresh == tool_fresh
    assert fresh["at"] == date.today().isoformat()
    for item in fresh["items"]:
        for key in ("id", "layer", "verified", "age_days", "freshness"):
            assert key in item, key


def test_read_memory_slash_and_encoded_match_tool():
    is_error, data = _read(server, f"memlayers://memory/{MEMORY_ID}")
    assert is_error is False
    assert data == api.get_memory(MEMORY_ID)
    tool_error, tool_data = _call_tool(server, "get_memory", {"id": MEMORY_ID})
    assert tool_error is False
    assert data == tool_data

    encoded = MEMORY_ID.replace("/", "%2F")
    is_error, data2 = _read(server, f"memlayers://memory/{encoded}")
    assert is_error is False
    assert data2 == data


def test_read_memory_missing_reports_error():
    is_error, data = _read(server, "memlayers://memory/memory/facts/not-exist.md")
    assert is_error is True
    assert "记忆不存在" in str(data)


def test_stdio_entrypoint_serves_resources(tmp_path):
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
            resources = await client.list_resources()
            templates = await client.list_resource_templates()
            result = await client.read_resource("memlayers://layers")
            return resources, templates, result

    resources, templates, result = asyncio.run(asyncio.wait_for(runner(), timeout=60))
    assert {str(r.uri) for r in resources.resources} == STATIC_URIS
    assert {t.uri_template for t in templates.resource_templates} == {TEMPLATE_URI}
    payload = json.loads(result.contents[0].text)
    assert [layer["layer"] for layer in payload["layers"]] == ["L0", "L1", "L2", "L3"]
