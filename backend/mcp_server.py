"""M10 段1：MemLayers 只读 MCP server（stdio）。

五个只读工具薄封装现有后端（不复制逻辑）：
- search_memories：复用 app.run_search（与 REST /search 同字段）
- ask_memory：复用 app.run_ask（与 REST /ask 同字段）
- list_layers：复用 app.get_layers（与 REST /layers 同字段）
- get_memory：复用 app.get_memory（与 REST /memories/{id} 同字段）
- freshness_report：复用 app.get_freshness（与 REST /freshness 同字段）

配置沿用现有环境变量（MEMLAYERS_VAULT / MEMLAYERS_SANDBOX_DIR /
MEMLAYERS_INDEX_PATH / MEMLAYERS_LLM_*），不新增配置文件；默认 sample-vault。
stdio 红线：stdout 只走协议，日志全部 stderr，无启动横幅、无 print。
启动：python -m backend.mcp_server
"""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from . import app as api
from .app import run_ask, run_search

VERSION = __version__

server = MCPServer(
    name="memlayers",
    version=VERSION,
    instructions=(
        "MemLayers 分层记忆治理的只读接口。检索/问答结果中的 freshness、冲突标注、"
        "preferred 与 low_confidence 语义原样透传：检测到冲突时以 preferred 条目为准；"
        "low_confidence 为真表示库内无足够依据，必须明确回答不知道，不得编造。"
        "检索与问答需要索引已存在，否则返回索引未建立的错误提示。"
    ),
    log_level="WARNING",
)


@server.tool(
    description=(
        "混合/向量/关键词检索分层记忆库，返回 chunk 列表（路径、标题链、片段、layer、"
        "verified、freshness、冲突标注 conflict_group/preferred/conflict_with、low_confidence）。"
        "冲突条目以 preferred 为准；low_confidence 为真表示证据不足、不要当作确定结论。"
        "字段与 REST /search 一致。"
    )
)
def search_memories(
    query: str,
    k: int = 5,
    mode: Literal["hybrid", "vector", "keyword"] = "hybrid",
) -> dict:
    """检索记忆库（只读）。"""
    try:
        return run_search(query, k=k, mode=mode)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@server.tool(
    description=(
        "对记忆库提问，返回带引用的回答（answer、citations、conflict、low_confidence、mode、"
        "degraded 等，字段与 REST /ask 一致）。冲突时以 preferred 条目为准并在回答与引用中标注；"
        "low_confidence 为真时确定性拒答并明确说不知道，不得编造或补全。"
    )
)
def ask_memory(question: str, k: int = 5) -> dict:
    """问答记忆库（只读）。"""
    try:
        return run_ask(question, k=k)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@server.tool(
    description=(
        "四层记忆概览：每层条目数与字符占用；L0 拆 KERNEL.md / user.md 子项配额与占用率。"
        "字段与 REST /layers 一致。"
    )
)
def list_layers() -> dict:
    """列出四层记忆概览（只读）。"""
    return api.get_layers()


@server.tool(
    description=(
        "按 id（相对 vault 的路径，如 memory/facts/local-model-port.md）读取单条记忆详情："
        "id/title/tags/verified/freshness/content/path/warnings；freshness 按当前日期现算。"
        "字段与 REST /memories/{id} 一致；不存在时报错。"
    )
)
def get_memory(id: str) -> dict:
    """读取单条记忆详情（只读）。"""
    try:
        return api.get_memory(id)
    except HTTPException as exc:
        raise ToolError(str(exc.detail)) from exc


@server.tool(
    description=(
        "时间轴保鲜报告：返回今天每条记忆的 verified/age_days/freshness 与汇总计数。"
        "字段与 REST /freshness 一致。"
    )
)
def freshness_report() -> dict:
    """生成保鲜报告（只读，按当前日期现算）。"""
    return api.get_freshness(at=None)


def main() -> None:
    """stdio 入口：协议走 stdout，日志经 SDK 走 stderr。"""
    server.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
