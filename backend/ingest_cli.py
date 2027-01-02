"""M15 摄入 CLI：直连后端逻辑（不经 HTTP），口径与 REST /ingest* 一致。

子命令（python -m backend.ingest_cli）：
- list [--status pending|approved|discarded|failed|all]  待审任务列表（默认 pending）
- show <task_id>      任务详情：候选要点、来源、预检相似/冲突、阶段耗时、错误与回执
- approve <task_id>   确认入库（复用 app.approve_ingest：写锁内走 run_feed(apply=True) 落沙盒）
- discard <task_id>   丢弃待审任务（复用 app.discard_ingest：只改状态，不写记忆库）
- add <url|text> [--title 标题] [--wait]  建摄入任务（http(s):// 开头按 url 投喂，其余按 text）；
  媒体链接后台异步执行（execution=async，立即返回 running + 当前阶段），加 --wait 则等完成

口径：approve 才落盘记忆库、未落盘（如 L0 满）保持 pending；任务与候选存
.sandbox/ingest/（MEMLAYERS_INGEST_DIR 可覆盖），不进源 vault。退出码 0 成功 / 1 失败。
"""

from __future__ import annotations

import argparse
import sys
import urllib.parse

from fastapi import HTTPException

from .app import (
    IngestRequest,
    approve_ingest,
    discard_ingest,
    get_ingest_detail,
    get_ingest_list,
    post_ingest,
)
from .ingest import wait_for_task

STATUS_CHOICES = ("pending", "approved", "discarded", "failed", "all")


def _ensure_utf8(stream) -> None:
    """Windows 管道重定向时尽量以 UTF-8 输出中文，失败则忽略。"""
    reconf = getattr(stream, "reconfigure", None)
    if reconf is None:
        return
    try:
        reconf(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        pass


def _fmt_ms(ms) -> str:
    if ms is None:
        return "—"
    try:
        value = int(ms)
    except (TypeError, ValueError):
        return str(ms)
    if value < 1000:
        return f"{value}ms"
    return f"{value / 1000:.1f}s"


def _looks_like_url(value: str) -> bool:
    parts = urllib.parse.urlsplit((value or "").strip())
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def _detail_text(exc: HTTPException) -> str:
    """HTTPException.detail → 中文多行错误（对象型 detail 展开 task_id/阶段/错误码/降级提示）。"""
    detail = exc.detail
    if isinstance(detail, dict):
        lines = [str(detail.get("message") or "请求失败")]
        if detail.get("task_id"):
            lines.append(f"任务：{detail['task_id']}（状态 {detail.get('status') or 'failed'}）")
        if detail.get("stage"):
            lines.append(f"失败阶段：{detail['stage']}")
        if detail.get("code"):
            lines.append(f"错误码：{detail['code']}")
        if detail.get("hint"):
            lines.append(f"降级建议：{detail['hint']}")
        feed = detail.get("feed")
        if isinstance(feed, dict):
            why = feed.get("reason") or "未落盘"
            lines.append(f"原因：{why}")
            for warn in feed.get("warnings") or []:
                lines.append(f"提示：{warn}")
            if feed.get("l0"):
                l0 = feed["l0"]
                lines.append(f"L0 容量：{l0.get('chars_after')} / {l0.get('limit')}")
        return "\n".join(lines)
    return str(detail)


def _source_text(source: dict | None) -> str:
    src = source or {}
    kind = src.get("type")
    if kind == "url":
        return f"url {src.get('final_url') or src.get('url') or '—'}"
    if kind == "media":
        if src.get("url"):
            return f"media {src.get('url')}"
        return f"media 本地文件 {src.get('media_file') or '—'}"
    if kind == "text":
        return "text 用户提供的文本"
    return str(kind or "—")


def _stages_brief(stages: list[dict] | None) -> str:
    parts = []
    for st in stages or []:
        name = st.get("name") or "?"
        status = st.get("status") or "—"
        parts.append(f"{name} {status} {_fmt_ms(st.get('duration_ms'))}")
    return " · ".join(parts) if parts else "—"


def _precheck_brief(task: dict) -> str:
    pre = task.get("precheck") or {}
    similar = pre.get("similar") or []
    conflicts = pre.get("conflicts") or []
    if not pre.get("ran"):
        return f"预检未完成：{pre.get('note') or '无结果'}（仅提示不拦截）"
    if pre.get("note"):
        return str(pre["note"])
    return f"相似 {len(similar)} · 冲突 {len(conflicts)}（仅标注不拦截）"


def cmd_list(args) -> int:
    status = None if args.status == "all" else args.status
    data = get_ingest_list(status=status)
    items = data.get("items") or []
    label = "全部任务" if status is None else f"{status} 任务"
    if not items:
        print(f"没有 {label}")
        return 0
    print(f"{label}：{len(items)} 条")
    for idx, item in enumerate(items, 1):
        mode = item.get("mode") or "—"
        bits = [
            f"mode={mode}",
            f"建议 {item.get('suggested_layer') or '—'}",
            f"相似 {item.get('similar_count') or 0}",
            f"冲突 {item.get('conflict_count') or 0}",
            f"耗时 {_fmt_ms(item.get('duration_ms'))}",
        ]
        if item.get("status") != "pending":
            bits.insert(0, f"状态 {item.get('status')}")
        if item.get("status") == "running":
            bits.insert(1, f"阶段 {item.get('current_stage') or '—'}")
            bits.insert(2, f"已用 {_fmt_ms(item.get('elapsed_ms'))}")
        if item.get("error_code"):
            bits.append(f"错误码 {item.get('error_code')}")
        source = item.get("source_url") or item.get("source_type") or "—"
        print(f"[{idx}] {item.get('id')}  {item.get('title') or '（无标题）'}")
        print(f"    来源：{source}")
        print(f"    {' · '.join(bits)}")
    return 0


def cmd_show(args) -> int:
    task = get_ingest_detail(args.task_id)
    draft = task.get("draft") or {}
    pre = task.get("precheck") or {}
    approval = task.get("approval") or {}
    discard = task.get("discard") or {}
    error = task.get("error") or {}

    print(f"任务 {task.get('id')}")
    print(f"状态：{task.get('status')} · execution={task.get('execution')}")
    if task.get("status") == "running":
        print(f"当前阶段：{task.get('current_stage') or '—'} · 已用 {_fmt_ms(task.get('elapsed_ms'))}（后台执行中，稍后重新 show）")
    print(f"标题：{task.get('title') or '（无标题）'}")
    print(f"来源：{_source_text(task.get('source'))}")
    print(f"创建：{task.get('created_at')} · 更新：{task.get('updated_at')} · 耗时 {_fmt_ms(task.get('duration_ms'))}")

    if draft:
        mode_line = f"模式：{draft.get('mode') or '—'}"
        if draft.get("degraded"):
            mode_line += f"（降级：{draft.get('degrade_reason') or '—'}）"
        mode_line += f" · 建议层级 {draft.get('suggested_layer') or '—'}"
        print(mode_line)
        points = draft.get("points") or []
        print(f"要点（{len(points)}）：")
        for idx, point in enumerate(points, 1):
            print(f"  {idx}. {point}")
    else:
        print("候选：无（任务未完成提炼）")

    if pre:
        print(f"预检：{_precheck_brief(task)}")
        for sim in pre.get("similar") or []:
            score = sim.get("score")
            score_txt = f"{score:.3f}" if isinstance(score, (int, float)) else str(score)
            print(f"  相似：{sim.get('path')}（{score_txt}）")
        for conf in pre.get("conflicts") or []:
            print(f"  冲突：{conf.get('path')} · {conf.get('note') or ''}".rstrip(" ·"))

    print(f"阶段耗时：{_stages_brief(task.get('stages'))}")

    if error:
        print(f"失败：阶段 {error.get('stage') or '—'} · 错误码 {error.get('code') or '—'}")
        print(f"  原因：{error.get('message') or '—'}")
        if error.get("hint"):
            print(f"  降级提示：{error['hint']}")
    if approval:
        print(f"审批：已通过 {approval.get('approved_at') or '—'} · 写入 {approval.get('written_path') or '—'}")
    if discard:
        print(f"丢弃：{discard.get('discarded_at') or '—'}")
    return 0


def cmd_approve(args) -> int:
    task = approve_ingest(args.task_id)
    approval = task.get("approval") or {}
    print(f"已确认入库：{task.get('id')} → {approval.get('written_path') or '—'}（仅沙盒副本）")
    sync = (approval.get("feed") or {}).get("index_sync") or {}
    if sync.get("status") == "updated":
        print(
            f"索引：已增量同步（{sync.get('rebuilt_files')} 个文件 / "
            f"{sync.get('rebuilt_chunks')} 个 chunk）"
        )
    elif sync.get("status") == "dirty":
        print(f"索引：增量同步失败已标记 dirty（检索前会自动重试）：{sync.get('error') or '—'}")
    elif sync.get("status") == "skipped":
        print(f"索引：未同步（{sync.get('detail') or '索引尚未建立'}）")
    return 0


def cmd_discard(args) -> int:
    task = discard_ingest(args.task_id)
    print(f"已丢弃：{task.get('id')}（状态 discarded，未写入记忆库）")
    return 0


def cmd_add(args) -> int:
    content = (args.content or "").strip()
    if not content:
        print("错误：add 需要 url 或文本内容", file=sys.stderr)
        return 1
    req = IngestRequest(title=args.title)
    if _looks_like_url(content):
        req.url = content
    else:
        req.text = content
    task = post_ingest(req)
    if getattr(args, "wait", False) and task.get("status") == "running":
        task = wait_for_task(task["id"], timeout=getattr(args, "timeout", 600.0))
    if task.get("status") == "running":
        print(f"已建后台任务：{task.get('id')}（状态 running · execution={task.get('execution')}，未落盘）")
        print(f"当前阶段：{task.get('current_stage') or '—'}")
        print(f"下一步：python -m backend.ingest_cli show {task.get('id')} 轮询进度，或下次 add 加 --wait")
        return 0
    if task.get("status") == "failed":
        err = task.get("error") or {}
        print(f"任务失败：{task.get('id')}（状态 failed，阶段 {err.get('stage') or '—'}，错误码 {err.get('code') or '—'}）")
        print(f"原因：{err.get('message') or '—'}")
        if err.get("hint"):
            print(f"降级提示：{err['hint']}")
        return 1
    title = task.get("title") or "（无标题）"
    draft = task.get("draft") or {}
    print(f"已建任务：{task.get('id')}（状态 {task.get('status')}，未落盘）")
    print(f"标题：{title}")
    print(f"模式：{draft.get('mode') or '—'} · 建议层级 {draft.get('suggested_layer') or '—'}")
    print(f"预检：{_precheck_brief(task)}")
    print(f"下一步：python -m backend.ingest_cli show {task.get('id')} / approve {task.get('id')} / discard {task.get('id')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.ingest_cli",
        description="MemLayers 摄入 CLI（直连后端，口径与 REST /ingest* 一致；approve 才落盘）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="待审任务列表（默认 pending）")
    p_list.add_argument(
        "--status",
        choices=STATUS_CHOICES,
        default="pending",
        help="按状态筛选：pending/approved/discarded/failed/all（默认 pending）",
    )
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="任务详情")
    p_show.add_argument("task_id")
    p_show.set_defaults(func=cmd_show)

    p_approve = sub.add_parser("approve", help="确认入库（写入沙盒副本）")
    p_approve.add_argument("task_id")
    p_approve.set_defaults(func=cmd_approve)

    p_discard = sub.add_parser("discard", help="丢弃待审任务")
    p_discard.add_argument("task_id")
    p_discard.set_defaults(func=cmd_discard)

    p_add = sub.add_parser("add", help="建摄入任务（url 或文本）")
    p_add.add_argument("content", help="http(s) 链接按 url 投喂，其余按 text 投喂")
    p_add.add_argument("--title", default=None, help="可选标题，覆盖提炼标题")
    p_add.add_argument("--wait", action="store_true", help="媒体异步任务等待完成再输出（默认立即返回 running）")
    p_add.add_argument("--timeout", type=float, default=600.0, help="--wait 最长等待秒数（默认 600）")
    p_add.set_defaults(func=cmd_add)
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8(sys.stdout)
    _ensure_utf8(sys.stderr)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except HTTPException as exc:
        print(f"错误（{exc.status_code}）：{_detail_text(exc)}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
