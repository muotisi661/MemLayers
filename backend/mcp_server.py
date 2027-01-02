"""M10/M12：MemLayers MCP server（stdio）。

只读五件（始终注册，薄封装现有后端，不复制逻辑）：
- search_memories：复用 app.run_search（与 REST /search 同字段）
- ask_memory：复用 app.run_ask（与 REST /ask 同字段）
- list_layers：复用 app.get_layers（与 REST /layers 同字段）
- get_memory：复用 app.get_memory（与 REST /memories/{id} 同字段）
- freshness_report：复用 app.get_freshness（与 REST /freshness 同字段）

写工具（M12 三件 + M15 两件 + 优化段5 一键索引，默认关闭：仅环境变量 MEMLAYERS_MCP_WRITE=1
时注册，共六件、合计十一件）：
- feed_memory：复用 app.run_feed（与 REST POST /feed 同判定、同沙盒口径，走同一把写锁；
  写入成功自动对受影响文件增量同步索引）
- dream_preview：复用 app.run_dream_preview（只读预览，不落盘）
- dream_apply：复用 app.run_dream_apply（与 REST POST /dream/apply 同锁同重检，只写沙盒副本；
  改写成功自动对受影响文件增量同步索引）
- ingest_url：复用 app.post_ingest（与 REST POST /ingest 同口径：不落盘记忆库；媒体链接立即返回
  status=running 的任务 id 与轮询提示 poll，完成后变 pending 待审；文本/网页档同步落 pending）
- list_pending：复用 app.get_ingest_list(status="pending")（待审任务摘要，与 REST GET /ingest?status=pending 同字段）
- rebuild_index：复用 app.post_index_rebuild（与 REST POST /index/rebuild 同字段；手动增量刷新/重建
  索引的兜底入口，正常写入已自动同步）
M15 红线：不暴露 approve/discard——批准留给人（网页面板 / REST / CLI），工具描述写明。

只读资源（优化段3，默认注册，与写开关无关、始终只读）：
- memlayers://layers：四层概览（内容与 list_layers / GET /layers 一致）
- memlayers://freshness：时间轴保鲜报告（内容与 freshness_report / GET /freshness 一致，按当前日期现算）
- memlayers://memory/{+id}：单条记忆详情（内容与 get_memory / GET /memories/{id} 一致，freshness 现算；
  id 为相对 vault 路径，可直接写斜杠或 URL 编码）

配置沿用现有环境变量（MEMLAYERS_VAULT / MEMLAYERS_SANDBOX_DIR /
MEMLAYERS_INDEX_PATH / MEMLAYERS_LLM_*），不新增配置文件；默认 sample-vault。
stdio 红线：stdout 只走协议，日志全部 stderr，无启动横幅、无 print。
启动：python -m backend.mcp_server（写工具：MEMLAYERS_MCP_WRITE=1 python -m backend.mcp_server）
"""

from __future__ import annotations

import json
import os
from typing import Literal

from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError

from . import __version__
from . import app as api
from .app import run_ask, run_dream_apply, run_dream_preview, run_feed, run_search
from .write_lock import LockTimeoutError

VERSION = __version__
WRITE_ENV = "MEMLAYERS_MCP_WRITE"

_READ_INSTRUCTIONS = (
    "MemLayers 分层记忆治理接口。检索/问答结果中的 freshness、冲突标注、"
    "preferred 与 low_confidence 语义原样透传：检测到冲突时以 preferred 条目为准；"
    "low_confidence 为真表示库内无足够依据，必须明确回答不知道，不得编造。"
    "检索与问答需要索引已存在，否则返回索引未建立的错误提示。"
    "只读资源 memlayers://layers、memlayers://freshness、memlayers://memory/{id}"
    " 与对应只读工具内容一致（JSON），新鲜度按当前日期现算；写开关不影响资源注册。"
)

_WRITE_INSTRUCTIONS = (
    "写工具已启用（MEMLAYERS_MCP_WRITE=1，共六件）：feed_memory 写入只落沙盒副本（源 vault 只读，"
    "POST /sandbox/reset 可恢复），判定口径与 REST POST /feed 一致；dream_preview 只读预览、"
    "不改库并返回 fingerprint；dream_apply 应用归并前必须先经 dream_preview 拿到 fingerprint "
    "并以 expected 传入，预览后状态已变会被拒绝（409）且不改写任何文件，写入同样只落沙盒副本。"
    "feed_memory / dream_apply 写入成功后自动对受影响文件做增量索引同步（返回 index_sync 字段："
    "updated/dirty/skipped；增量失败不回滚写入，会标记 dirty 并在下次检索前自动重试）。"
    "ingest_url 只建摄入任务、不写入记忆库：媒体链接后台异步执行（execution=async），"
    "立即返回任务 id 与 poll 轮询提示（GET /ingest/{id} 看 current_stage/stages/耗时），"
    "完成后转 pending 待审；list_pending 查看待审摘要；"
    "rebuild_index 手动增量重建/刷新索引（正常写入已自动同步，仅在外部改文件或 dirty 自动刷新失败时兜底）。"
    "不提供 approve/discard——是否入库必须由人确认（网页面板 / REST / CLI）。"
)


def write_enabled() -> bool:
    """写工具开关：仅 MEMLAYERS_MCP_WRITE=1 时启用，未设或其它值一律关闭。"""
    return os.environ.get(WRITE_ENV, "").strip() == "1"


def _http_error_text(exc: HTTPException) -> str:
    """HTTPException.detail → 字符串（对象型 detail 如媒体失败回执原样转 JSON，不丢字段）。"""
    detail = exc.detail
    if isinstance(detail, str):
        return detail
    return json.dumps(detail, ensure_ascii=False)


def create_server(write: bool | None = None) -> MCPServer:
    """构建 MCP server；write=None 时按环境变量决定是否注册写工具。"""
    enabled = write_enabled() if write is None else write
    srv = MCPServer(
        name="memlayers",
        version=VERSION,
        instructions=_READ_INSTRUCTIONS + (_WRITE_INSTRUCTIONS if enabled else ""),
        log_level="WARNING",
    )

    @srv.tool(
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

    @srv.tool(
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

    @srv.tool(
        description=(
            "四层记忆概览：每层条目数与字符占用；L0 拆 KERNEL.md / user.md 子项配额与占用率。"
            "字段与 REST /layers 一致。"
        )
    )
    def list_layers() -> dict:
        """列出四层记忆概览（只读）。"""
        return api.get_layers()

    @srv.tool(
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

    @srv.tool(
        description=(
            "时间轴保鲜报告：返回今天每条记忆的 verified/age_days/freshness 与汇总计数。"
            "字段与 REST /freshness 一致。"
        )
    )
    def freshness_report() -> dict:
        """生成保鲜报告（只读，按当前日期现算）。"""
        return api.get_freshness(at=None)

    # ---------- 只读资源（优化段3）：默认注册，写开关不影响 ----------

    def _as_json(payload: dict) -> str:
        return json.dumps(payload, ensure_ascii=False)

    @srv.resource(
        "memlayers://layers",
        name="layers",
        title="四层记忆概览",
        description=(
            "四层记忆概览（只读，JSON）：每层条目数与字符占用，L0 拆 KERNEL.md / user.md "
            "子项配额与占用率；内容与 list_layers 工具、REST GET /layers 一致。"
        ),
        mime_type="application/json",
    )
    def layers_resource() -> str:
        """四层概览资源（内容与 list_layers 工具一致）。"""
        return _as_json(api.get_layers())

    @srv.resource(
        "memlayers://freshness",
        name="freshness",
        title="保鲜报告（今天）",
        description=(
            "时间轴保鲜报告（只读，JSON）：按当前日期现算每条记忆的 verified/age_days/freshness "
            "与汇总计数，保鲜状态不落盘；内容与 freshness_report 工具、REST GET /freshness 一致。"
        ),
        mime_type="application/json",
    )
    def freshness_resource() -> str:
        """保鲜报告资源（内容与 freshness_report 工具一致）。"""
        return _as_json(api.get_freshness(at=None))

    @srv.resource(
        "memlayers://memory/{+id}",
        name="memory",
        title="单条记忆详情",
        description=(
            "按 id 读取单条记忆详情（只读，JSON）：id 为相对 vault 的路径，可直接写斜杠"
            "（如 memlayers://memory/memory/facts/local-model-port.md）或 URL 编码；"
            "返回 id/title/tags/verified/freshness/content/path/warnings，freshness 按当前日期现算。"
            "内容与 get_memory 工具、REST GET /memories/{id} 一致；不存在时报错。"
        ),
        mime_type="application/json",
    )
    def memory_resource(id: str) -> str:
        """单条记忆详情资源（内容与 get_memory 工具一致）。"""
        try:
            return _as_json(api.get_memory(id))
        except HTTPException as exc:
            raise ResourceError(str(exc.detail)) from exc

    if enabled:

        @srv.tool(
            description=(
                "投喂一条记忆到分层记忆库（写工具）。判定口径与 REST POST /feed 完全一致："
                "规则引擎顺序命中即停——易腐值（端口/IP/版本/价格/日期状态）→ L1 facts；"
                "约束/偏好祈使 → L0 候选（kernel/KERNEL.md）；流程/步骤 → L1 procedures；"
                "长文(>800字)或链接+出处 → L2 references；其余一句话事实 → L1 facts；"
                "判不了 → inbox。写入范围：只写沙盒副本（源 vault 只读，POST /sandbox/reset 可恢复），"
                "apply=true（默认）才落盘，apply=false 只判定不写；L0 满时只返回挤掉建议、"
                "不自动挤也不写入。写入成功后自动对受影响文件增量同步检索索引（返回 index_sync："
                "status=updated/dirty/skipped；增量失败不回滚写入，标记 dirty 并在下次检索前自动重试）。"
                "返回字段与 REST POST /feed 一致。"
            )
        )
        def feed_memory(text: str, title: str | None = None, apply: bool = True) -> dict:
            """投喂记忆（写沙盒副本；apply=false 只判定不落盘）。"""
            try:
                return run_feed(text, title=title, apply=apply)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            except LockTimeoutError as exc:
                raise ToolError(str(exc)) from exc
            except HTTPException as exc:
                raise ToolError(str(exc.detail)) from exc

        @srv.tool(
            description=(
                "dream 归并预览（只读，不落盘、不改库）：自动检测 L0/L1 同主题端口冲突"
                "（或显式传两条 ids），返回 conflict/mode/conflicts/rewrites/affected_files/"
                "files(diff)/warnings/fingerprint，applied 恒为 false。改写口径：以 verified "
                "较新者为准，整行替换旧端口并去掉补丁性括号注释；fingerprint 须原样传给 "
                "dream_apply 的 expected（apply 前会重检，状态已变会被拒绝）。"
            )
        )
        def dream_preview(ids: list[str] | None = None) -> dict:
            """归并预览（只读）。ids 省略自动检测；显式传正好两条条目 id。"""
            try:
                return run_dream_preview(ids)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            except LockTimeoutError as exc:
                raise ToolError(str(exc)) from exc
            except HTTPException as exc:
                raise ToolError(str(exc.detail)) from exc

        @srv.tool(
            description=(
                "应用 dream 归并到沙盒副本（写工具）：与 REST POST /dream/apply 同锁同重检，"
                "只写沙盒副本（源 vault 只读，POST /sandbox/reset 可恢复）。"
                "必须先调用 dream_preview 拿到 fingerprint 并以 expected 传入；apply 在写锁内"
                "重跑冲突检测并比对指纹，预览后状态已被改动（冲突消失/新增、目标文件被改）"
                "会以 409 拒绝且零改写，需重新 dream_preview 后再应用。"
                "expected 省略时按当前最新方案应用（兼容路径，不推荐）。"
                "改写成功后自动对受影响文件增量同步检索索引（返回 index_sync：status=updated/dirty/skipped；"
                "增量失败不回滚写入，标记 dirty 并在下次检索前自动重试）。"
                "返回字段与 REST POST /dream/apply 一致（applied/changed_files/receipt 等）。"
            )
        )
        def dream_apply(expected: str | None = None, ids: list[str] | None = None) -> dict:
            """应用归并（写沙盒副本）。expected 传 dream_preview 返回的 fingerprint。"""
            try:
                return run_dream_apply(ids, expected=expected)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            except LockTimeoutError as exc:
                raise ToolError(str(exc)) from exc
            except HTTPException as exc:
                raise ToolError(_http_error_text(exc)) from exc

        @srv.tool(
            description=(
                "按链接建 MemLayers 摄入任务（写工具）：薄封装 POST /ingest，口径一致，**默认不写入记忆库**。"
                "网页链接同步完成抓取抽正文、提炼（LLM 或摘录式降级）与预检（相似/冲突只标注不拦截），"
                "直接返回 status=pending 的待审任务；音视频链接（含响应为音视频流）改为后台异步执行"
                "（execution=async），本工具**立即返回 status=running 的任务 id 与 poll 字段"
                "（含状态查询地址 /ingest/{id}、建议轮询间隔）**，轮询 GET /ingest/{id} 看 current_stage/"
                "stages/elapsed_ms，完成变 pending（待审）或 failed（error 含 stage/code/hint）。"
                "任务与候选存 .sandbox/ingest/，源 vault 只读；抓取失败返回明确中文错误。"
                "本工具只建任务，**不提供 approve/discard**：是否入库必须由人在网页面板、"
                "REST POST /ingest/{id}/approve 或 CLI 里确认。"
            )
        )
        def ingest_url(url: str) -> dict:
            """按链接建摄入任务（不落盘记忆库）；媒体链接立即返回任务 id 与轮询提示。"""
            try:
                task = api.post_ingest(api.IngestRequest(url=url))
            except HTTPException as exc:
                raise ToolError(_http_error_text(exc)) from exc
            if task.get("status") == "running":
                task_id = task.get("id")
                task["poll"] = {
                    "task_id": task_id,
                    "interval_ms": 2000,
                    "status_url": f"/ingest/{task_id}",
                    "hint": (
                        "媒体摄入在后台线程执行（execution=async）：请轮询 GET /ingest/{task_id} "
                        "看 current_stage/stages/elapsed_ms，直到 status 变为 pending（待审）或 failed；"
                        "list_pending 只列已完成待审任务，不含 running。"
                    ),
                }
            return task

        @srv.tool(
            description=(
                "列出 MemLayers 待审（pending）摄入任务摘要：id/status/title/source_type/source_url/"
                "mode/suggested_layer/similar_count/conflict_count/duration_ms 等，按创建时间倒序。"
                "字段与 REST GET /ingest?status=pending 一致。只读；"
                "**不提供 approve/discard**——批准与丢弃必须由人操作（网页面板 / REST / CLI）。"
            )
        )
        def list_pending() -> dict:
            """看待审任务列表（只读；批准留给人）。"""
            return api.get_ingest_list(status="pending")

        @srv.tool(
            description=(
                "增量重建/刷新检索索引（写工具，手动兜底入口）：按文件 sha256 只重算变更/新增篇的 "
                "chunk、向量与语义画像，索引缺失或模型/维度变化时全量重建，与 REST POST /index/rebuild "
                "同口径同字段（chunk_count/file_count/rebuilt_files/skipped_files/full_rebuild 等）。"
                "正常情况下 feed_memory / dream_apply / approve 写入后已自动增量同步，本工具用于："
                "外部直接改动了沙盒笔记需要立刻可检索、写入回执 index_sync.status=dirty 且检索时自动"
                "刷新仍失败后的手动兜底。只操作索引文件，不改写任何记忆笔记，成功后会清除 dirty 标记。"
            )
        )
        def rebuild_index() -> dict:
            """手动增量重建/刷新索引（写工具；只操作索引，不改笔记）。"""
            try:
                return api.post_index_rebuild()
            except HTTPException as exc:
                raise ToolError(_http_error_text(exc)) from exc

    return srv


server = create_server()


def main() -> None:
    """stdio 入口：协议走 stdout，日志经 SDK 走 stderr。"""
    server.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
