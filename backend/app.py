"""M3 后端 API：FastAPI（段1+段2+段3+段4 dream 归并）。

读写口径（段3 起）：所有接口统一读**沙盒副本**（启动时从源 vault 复制，默认源为仓库内
sample-vault）；写接口只写沙盒，样本原件永不被改写。`POST /sandbox/reset` 一键从源恢复。
环境变量：
- MEMLAYERS_VAULT：源 vault 根目录，默认仓库内 sample-vault
- MEMLAYERS_SANDBOX_DIR：沙盒目录，默认仓库内 .sandbox/vault（.gitignore）
- MEMLAYERS_HOST / MEMLAYERS_PORT：uvicorn 监听地址，默认 127.0.0.1:8000
- MEMLAYERS_TOKEN：可选访问令牌；设定后所有 API 路由要求 Authorization: Bearer <token>，
  静态页面与 /health 豁免。MEMLAYERS_HOST 非 loopback 时必须设定，否则拒绝启动
启动：python -m backend.app 或 uvicorn backend.app:app
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import sys
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import __version__, embedding, ingest
from .answer import answer_question
from .dream import build_plan, plan_to_dict, snippet_after
from .indexer import (
    clear_dirty_marker,
    index_path,
    mark_dirty,
    rebuild_index,
    refresh_if_dirty,
    sync_index_paths,
)
from .parser import Layer, MemoryEntry, parse_vault
from .rules import KERNEL_PATH, Decision, classify
from .sandbox import SandboxError, ensure_sandbox, reset_sandbox, source_dir
from .search import search_index
from .write_lock import LockTimeoutError, write_lock

# L0 子项字符硬上限，与 vendor/amk.py 的 DEFAULT_LIMIT、DEFAULT_USER_LIMIT 口径一致
L0_KERNEL_LIMIT = 2200  # kernel/KERNEL.md
L0_USER_LIMIT = 1375  # kernel/user.md
L0_CHAR_LIMIT = L0_KERNEL_LIMIT  # 兼容段1导出的常量名

# 仓库根目录（backend/ 的上一级）
_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_VAULT = _REPO_ROOT / "sample-vault"


# ---------- 访问控制：可选 Bearer token + 非 loopback 启动闸门 ----------

# 受保护的 API 路由前缀；静态页面（/ 与静态资源）与 /health 豁免
_PROTECTED_PREFIXES = (
    "/layers",
    "/memories",
    "/freshness",
    "/feed",
    "/dream",
    "/sandbox",
    "/index",
    "/search",
    "/ask",
    "/ingest",
)

# 启动闸门提示：暴露到非 loopback 接口却未设 token
_GATE_ERROR = (
    "拒绝启动：MEMLAYERS_HOST={host} 不是本机回环地址（loopback），"
    "但未设置 MEMLAYERS_TOKEN。暴露到网络接口前必须先设访问令牌，"
    "例如：MEMLAYERS_TOKEN=<随机长串>（生成建议见 README 安全说明）。"
)


def env_token() -> str | None:
    """读取 MEMLAYERS_TOKEN（每次现读环境变量）；空串视为未设置。"""
    token = os.environ.get("MEMLAYERS_TOKEN", "").strip()
    return token or None


def is_loopback_host(host: str) -> bool:
    """判断监听地址是否为本机回环：localhost / 127.0.0.0/8 / ::1（含 [::1] 写法）。"""
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def check_startup_security(host: str | None = None, token: str | None = None) -> str | None:
    """启动闸门（纯函数）：配置可启动返回 None，否则返回中文错误文案。"""
    host = os.environ.get("MEMLAYERS_HOST", "127.0.0.1") if host is None else host
    token = env_token() if token is None else (token.strip() or None)
    if not is_loopback_host(host) and not token:
        return _GATE_ERROR.format(host=host)
    return None


def enforce_startup_security() -> None:
    """启动前调用：配置不满足暴露要求时打印明确错误并以非零码退出。"""
    problem = check_startup_security()
    if problem:
        print(problem, file=sys.stderr)
        raise SystemExit(2)


def _is_protected_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _PROTECTED_PREFIXES)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动时把源 vault 复制到沙盒，并把上次进程遗留的 running 摄入任务标 failed；配置非法留给请求时报 400。"""
    try:
        ensure_sandbox()
    except SandboxError:
        pass
    try:
        ingest.recover_stale_tasks()
    except OSError:
        pass
    yield


app = FastAPI(
    title="MemLayers API",
    version=__version__,
    description=(
        "分层记忆治理后端：四层概览、条目列表/详情、时间轴保鲜、投喂判定、"
        "dream 归并预览/应用与沙盒副本、M6 混合检索（/index/rebuild 与 /search）"
        "（只读接口统一读沙盒，写接口只写沙盒，reset 后即样本原件）"
    ),
    lifespan=lifespan,
)


@app.exception_handler(LockTimeoutError)
async def _lock_timeout_handler(_: Request, exc: LockTimeoutError) -> JSONResponse:
    """跨进程写锁超时 → 503，中文说明哪个锁文件被占用、如何重试。"""
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.middleware("http")
async def api_token_guard(request: Request, call_next):
    """设了 MEMLAYERS_TOKEN 时，受保护 API 路由必须带正确的 Bearer token，否则 401。"""
    token = env_token()
    if token and _is_protected_path(request.url.path):
        header = request.headers.get("authorization", "")
        scheme, _, provided = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(provided.strip(), token):
            return JSONResponse(
                {"detail": "需要访问令牌：请求头 Authorization: Bearer <token>（MEMLAYERS_TOKEN）"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
    return await call_next(request)


def get_vault_dir() -> Path:
    """当前读取的 vault 目录：统一为沙盒副本（每次请求现读环境变量）。"""
    try:
        return ensure_sandbox()
    except SandboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _load_entries(today: date | None = None) -> list[MemoryEntry]:
    """按给定日期（默认今天）现算 freshness 的解析结果。"""
    return parse_vault(get_vault_dir(), today=today or date.today())


def _chars_of(entry: MemoryEntry) -> int:
    """字符占用口径：去 frontmatter 后的正文 strip 长度，与 amk 的 usage 一致。"""
    return len(entry.content.strip())


def _l0_limit_of(entry: MemoryEntry) -> int:
    """L0 子项配额：user.md 独立 1375，其余（KERNEL.md）2200。"""
    return L0_USER_LIMIT if entry.id == "kernel/user.md" else L0_KERNEL_LIMIT


def _entry_summary(entry: MemoryEntry) -> dict:
    return {
        "id": entry.id,
        "title": entry.title,
        "tags": entry.tags,
        "verified": entry.verified.isoformat() if entry.verified else None,
        "freshness": entry.freshness.value,
    }


@app.get("/layers")
def get_layers() -> dict:
    """四层概览：每层条目数、字符占用；L0 拆两个子项配额并给合计占用率。"""
    entries = _load_entries()
    layers = []
    for layer in Layer:
        items = [e for e in entries if e.layer == layer]
        chars = sum(_chars_of(e) for e in items)
        row = {"layer": layer.value, "count": len(items), "chars": chars}
        if layer == Layer.L0:
            subitems = []
            for e in items:
                sub_chars = _chars_of(e)
                limit = _l0_limit_of(e)
                subitems.append(
                    {
                        "id": e.id,
                        "chars": sub_chars,
                        "limit": limit,
                        "usage_rate": round(sub_chars / limit, 4),
                    }
                )
            total_limit = sum(s["limit"] for s in subitems)
            row["limit"] = total_limit
            row["usage_rate"] = round(chars / total_limit, 4) if total_limit else 0.0
            row["subitems"] = subitems
        layers.append(row)
    return {"layers": layers, "total_entries": len(entries)}


@app.get("/memories")
def get_memories(
    layer: Layer | None = Query(default=None, description="按层筛选：L0/L1/L2/L3，省略返回全部"),
) -> dict:
    """条目列表：id/title/tags/verified/freshness（freshness 按请求时刻现算）。"""
    entries = _load_entries()
    if layer is not None:
        entries = [e for e in entries if e.layer == layer]
    items = [_entry_summary(e) for e in entries]
    return {
        "layer": layer.value if layer else None,
        "count": len(items),
        "items": items,
    }


@app.get("/memories/{entry_id:path}")
def get_memory(entry_id: str) -> dict:
    """条目详情：列表字段 + content、path、warnings；不存在返回 404。"""
    for entry in _load_entries():
        if entry.id == entry_id:
            detail = _entry_summary(entry)
            detail.update(
                {
                    "content": entry.content,
                    "path": entry.path,
                    "warnings": entry.warnings,
                }
            )
            return detail
    raise HTTPException(status_code=404, detail=f"记忆不存在：{entry_id}")


@app.get("/freshness")
def get_freshness(
    at: date | None = Query(default=None, description="时间轴日期 YYYY-MM-DD，省略为今天"),
) -> dict:
    """时间轴现算：每条在该日期的 verified/age_days/freshness。格式错 422。"""
    target = at or date.today()
    entries = _load_entries(today=target)
    items = []
    for e in entries:
        age_days = (target - e.verified).days if e.verified else None
        items.append(
            {
                "id": e.id,
                "layer": e.layer.value,
                "verified": e.verified.isoformat() if e.verified else None,
                "age_days": age_days,
                "freshness": e.freshness.value,
            }
        )
    return {"at": target.isoformat(), "count": len(items), "items": items}


# ---------- 段3：沙盒副本 ----------


def _write_text(path: Path, text: str) -> None:
    """统一 LF 写入，避免 Windows 上 CRLF 混入 frontmatter。"""
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _rel_target(sandbox: Path, rel: str) -> Path:
    """把相对路径解析到沙盒内；越出沙盒直接 400（防路径穿越）。"""
    root = sandbox.resolve()
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise HTTPException(status_code=400, detail=f"目标路径越出沙盒：{rel}")
    return target


def _unique_target(sandbox: Path, rel: str) -> Path:
    """目标已存在时追加 -2、-3 后缀，不覆盖已有笔记。"""
    target = _rel_target(sandbox, rel)
    if not target.exists():
        return target
    i = 2
    while True:
        cand = target.with_name(f"{target.stem}-{i}{target.suffix}")
        if not cand.exists():
            return cand
        i += 1


def _derive_title(content: str, title: str | None) -> str:
    if title and title.strip():
        return " ".join(title.split())[:60]
    first = " ".join(content.strip().split())
    return first[:24] or "未命名"


def _write_new_entry(sandbox: Path, decision: Decision, content: str, title: str | None) -> str:
    """把判定结果落成一篇沙盒笔记，返回相对沙盒的 posix 路径。"""
    today = date.today()
    target = _unique_target(sandbox, decision.target_path or "")
    target.parent.mkdir(parents=True, exist_ok=True)
    fm = ["---", f"tags: [{', '.join(decision.tags)}]", f"verified: {today.isoformat()}"]
    if decision.volatility:
        fm.append(f"volatility: {decision.volatility}")
    if decision.shelf_life_days:
        fm.append(f"shelf_life_days: {decision.shelf_life_days}")
    fm.append("---")
    body = "\n".join(fm) + f"\n\n# {_derive_title(content, title)}\n\n{content.strip()}\n"
    _write_text(target, body)
    return target.relative_to(sandbox.resolve()).as_posix()


def _append_l0(sandbox: Path, content: str, today: date) -> str:
    """L0 未满时把约束追加成 KERNEL.md 的一条列表项，返回相对沙盒路径。"""
    target = _rel_target(sandbox, KERNEL_PATH)
    line = f"- {content.strip()}"
    if target.exists():
        text = target.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            text += "\n"
        text += line + "\n"
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        text = f"---\ntags: [kernel]\nverified: {today.isoformat()}\n---\n\n# 内核记忆\n\n{line}\n"
    _write_text(target, text)
    return KERNEL_PATH


def _l0_capacity(sandbox: Path, content: str) -> dict:
    """L0 候选的容量判定与挤掉建议（只建议不自动挤）。"""
    today = date.today()
    entries = parse_vault(sandbox, today=today)
    l0 = [e for e in entries if e.layer == Layer.L0]
    kernel = next((e for e in l0 if e.id == KERNEL_PATH), None)
    current = _chars_of(kernel) if kernel else 0
    add = 1 + len(f"- {content.strip()}")  # 换行 + 新列表项
    chars_after = current + add
    full = chars_after > L0_KERNEL_LIMIT
    info = {
        "subitem": KERNEL_PATH,
        "limit": L0_KERNEL_LIMIT,
        "current_chars": current,
        "chars_after": chars_after,
        "full": full,
    }
    if full:
        candidates = []
        for e in l0:
            age = (today - e.verified).days if e.verified else None
            candidates.append(
                {
                    "id": e.id,
                    "chars": _chars_of(e),
                    "verified": e.verified.isoformat() if e.verified else None,
                    "age_days": age,
                }
            )
        # 挤掉建议：占用最大优先，并列时最久未验证优先（两者都要参考，仅建议不自动挤）
        candidates.sort(
            key=lambda c: (-c["chars"], -(c["age_days"] if c["age_days"] is not None else -1))
        )
        info["eviction"] = {
            "auto_evict": False,
            "policy": "占用最大且最久未验证：先按 chars 降序，并列再按 age_days 降序",
            "suggested": candidates[0] if candidates else None,
            "candidates": candidates,
        }
    return info


@app.get("/sandbox")
def get_sandbox() -> dict:
    """沙盒状态：当前读取的是沙盒副本，源为只读原件。"""
    sandbox = get_vault_dir()
    entries = parse_vault(sandbox)
    return {
        "active": True,
        "sandbox": sandbox.name,
        "source": source_dir().name,
        "entries": len(entries),
        "read_mode": "sandbox",
    }


@app.post("/sandbox/reset")
def post_sandbox_reset() -> dict:
    """一键恢复：清空沙盒并从源重新复制，reset 后沙盒即样本原件。"""
    try:
        sandbox = reset_sandbox()
    except SandboxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    entries = parse_vault(sandbox)
    return {
        "reset": True,
        "sandbox": sandbox.name,
        "source": source_dir().name,
        "entries": len(entries),
    }


# ---------- 段3：投喂判定 ----------


class FeedRequest(BaseModel):
    """POST /feed 请求体：content 必填；apply 为真才写沙盒。"""

    content: str = Field(..., description="待投喂的文本")
    title: str | None = Field(default=None, description="可选标题，用于生成文件名与标题行")
    apply: bool = Field(default=False, description="为真时才写入沙盒；默认只判定不落盘")


def _sync_index_after_write(vault: Path, paths: list[str]) -> dict:
    """写后增量同步索引：失败不回滚写入，标记 dirty 并在返回体给出明确原因。"""
    db = index_path()
    try:
        return sync_index_paths(vault, paths, db_path=db)
    except Exception as exc:  # 极端兜底：索引层任何异常都不能让写请求失败
        error = f"{type(exc).__name__}: {exc}"
        try:
            mark_dirty(db, paths, error)
        except Exception:
            pass
        return {
            "paths": list(paths),
            "status": "dirty",
            "error": error,
            "detail": "写入已保留；索引已标记 dirty，下次检索前会自动重试增量刷新",
        }


def _index_sync_warnings(sync: dict | None) -> list[str]:
    """索引同步失败时追加到 warnings 的中文明示（成功/跳过不插话）。"""
    if not sync or sync.get("status") != "dirty":
        return []
    return [
        "索引增量更新失败，写入已保留并标记 dirty，检索前会自动重试："
        f"{sync.get('error') or '未知错误'}"
    ]


def run_feed(content: str, title: str | None = None, apply: bool = False) -> dict:
    """投喂核心（REST POST /feed 与 MCP feed_memory 共用）：判定 + 可选写沙盒。

    判定：规则引擎顺序命中即停，返回层级 + 理由 + 目标路径。
    写入：apply=true 才写沙盒副本（源 vault 只读）；L0 满只给挤掉建议、不自动挤也不写。
    并发：整段持全局写锁（write_lock），与 dream apply 共用同一把锁，避免并发改写交错。
    """
    if not isinstance(content, str):
        raise ValueError("content 必须是字符串")
    with write_lock():
        decision = classify(content, title=title)
        sandbox = get_vault_dir()
        result = {
            "layer": decision.layer,
            "kind": decision.kind,
            "rule": decision.rule,
            "reason": decision.reason,
            "volatility": decision.volatility,
            "shelf_life_days": decision.shelf_life_days,
            "target_path": decision.target_path,
            "tags": decision.tags,
            "warnings": list(decision.warnings),
            "apply_requested": apply,
            "applied": False,
            "written_path": None,
            "l0": None,
        }
        blocked = False
        if decision.layer == "L0":
            info = _l0_capacity(sandbox, content)
            result["l0"] = info
            if info["full"]:
                blocked = True
                sug = (info.get("eviction") or {}).get("suggested")
                sug_desc = f"{sug['id']}（{sug['chars']} 字符）" if sug else "无候选"
                result["reason"] += (
                    f" L0 已满（{info['chars_after']}/{info['limit']}），建议挤掉 {sug_desc}；"
                    "不自动挤，需人工确认。"
                )
                if apply:
                    result["warnings"].append("L0 已满，未写入；请确认挤掉建议后再操作")

        if apply and not blocked:
            today = date.today()
            if decision.layer == "L0":
                result["written_path"] = _append_l0(sandbox, content, today)
            else:
                result["written_path"] = _write_new_entry(sandbox, decision, content, title)
            result["applied"] = True
            sync = _sync_index_after_write(sandbox, [result["written_path"]])
            result["index_sync"] = sync
            result["warnings"].extend(_index_sync_warnings(sync))

        return result


@app.post("/feed")
def post_feed(req: FeedRequest) -> dict:
    """投喂判定：规则引擎顺序命中即停，返回层级 + 理由 + 目标路径；apply=true 才写沙盒。"""
    return run_feed(req.content, title=req.title, apply=req.apply)


# ---------- 段4：dream 归并（预览不落盘；应用只写沙盒） ----------


def validate_dream_ids(ids: list[str] | None) -> list[str] | None:
    """校验并清理 /dream/* 的两条冲突条目 id（REST 与 MCP 共用同一口径）。"""
    if ids is None:
        return None
    if len(ids) != 2:
        raise ValueError("ids 必须正好两条（冲突的两个条目 id）")
    cleaned = [s.strip() for s in ids]
    if not all(cleaned):
        raise ValueError("ids 不能包含空字符串")
    if cleaned[0] == cleaned[1]:
        raise ValueError("ids 不能是同一个条目")
    return cleaned


class DreamRequest(BaseModel):
    """POST /dream/preview 与 /dream/apply 请求体：ids 省略则自动检测冲突对。"""

    ids: list[str] | None = Field(
        default=None,
        description="两条冲突条目 id（相对 vault，按旧→新或任意顺序；verified 较新者为准）；省略自动检测",
    )
    expected: str | None = Field(
        default=None,
        description="预览返回的 fingerprint；提供时 apply 前重新检测冲突，状态已变（冲突消失/新增/文件被改）返回 409",
    )

    @field_validator("ids")
    @classmethod
    def _check_ids(cls, v: list[str] | None) -> list[str] | None:
        return validate_dream_ids(v)


def _plan_or_404(ids: list[str] | None):
    """读沙盒生成归并方案；id 数量/格式错抛 ValueError，显式 id 不存在返回 404。"""
    cleaned = validate_dream_ids(ids)
    sandbox = get_vault_dir()
    try:
        return sandbox, build_plan(sandbox, ids=cleaned)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"记忆不存在：{exc.args[0]}") from exc


def run_dream_preview(ids: list[str] | None = None) -> dict:
    """归并预览核心（REST /dream/preview 与 MCP dream_preview 共用）：只读不落盘。"""
    with write_lock():
        _, plan = _plan_or_404(ids)
        return plan_to_dict(plan)


def _stale_preview_detail(plan) -> str:
    """apply 前重检失败时的明确错误：说明当前冲突状态，要求重新预览。"""
    if plan.rewrites:
        pairs = "；".join(
            f"{r.target_id} 与 {r.source_id}（{r.old_value} → {r.new_value}）" for r in plan.rewrites
        )
        state = f"当前待归并冲突 {len(plan.rewrites)} 条：{pairs}"
    else:
        state = "当前无待归并冲突（预览时的冲突已消失或已被处理）"
    return (
        f"预览后状态已变更，拒绝 apply（未改写任何文件）：{state}。"
        "请重新调用 POST /dream/preview 获取最新方案与 fingerprint 后再应用。"
    )


@app.post("/dream/preview")
def post_dream_preview(req: DreamRequest | None = None) -> dict:
    """归并预览：返回改写 diff（旧句→新句）、受影响文件与 fingerprint，不落盘。"""
    ids = req.ids if req else None
    return run_dream_preview(ids)


def run_dream_apply(ids: list[str] | None = None, expected: str | None = None) -> dict:
    """应用归并核心：在全局写锁内先重跑冲突检测；expected 指纹不一致则 409 拒绝。

    expected 为 None 时按当前最新方案应用（兼容旧调用）；提供时必须是最近一次
    预览返回的 fingerprint，冲突消失/新增/目标文件被改都会导致不一致而拒绝改写。
    """
    with write_lock():
        sandbox, plan = _plan_or_404(ids)
        preview = plan_to_dict(plan)
        if expected is not None and expected.strip() != preview["fingerprint"]:
            raise HTTPException(status_code=409, detail=_stale_preview_detail(plan))
        changed_files = []
        for f in plan.files:
            target = _rel_target(sandbox, f.path)
            # 保留原文件行尾（CRLF/LF），不经过通用换行转换
            with target.open("w", encoding="utf-8", newline="") as fh:
                fh.write(f.after_text)
            changed_files.append(
                {
                    "path": f.path,
                    "old_sentence": f.old_sentence,
                    "new_sentence": f.new_sentence,
                    "after_snippet": snippet_after(f),
                    "diff": f.diff,
                }
            )
        preview["applied"] = bool(changed_files)
        preview["changed_files"] = changed_files
        preview["receipt"] = {
            "changed_count": len(changed_files),
            "changed_paths": [c["path"] for c in changed_files],
            "sandbox": sandbox.name,
            "restore": "POST /sandbox/reset",
        }
        preview["message"] = (
            f"已改写 {len(changed_files)} 个文件（沙盒副本），POST /sandbox/reset 可恢复"
            if changed_files
            else "未发现可应用的冲突改写"
        )
        if changed_files:
            sync = _sync_index_after_write(sandbox, [c["path"] for c in changed_files])
            preview["index_sync"] = sync
            preview["warnings"] = list(preview.get("warnings") or []) + _index_sync_warnings(sync)
        return preview


@app.post("/dream/apply")
def post_dream_apply(req: DreamRequest | None = None) -> dict:
    """应用归并到沙盒副本：改写原句 + 更新 verified，返回回执（改了哪些文件、改后片段）。"""
    ids = req.ids if req else None
    expected = req.expected if req else None
    return run_dream_apply(ids, expected=expected)


@app.post("/index/rebuild")
def post_index_rebuild() -> dict:
    """对沙盒库切分 + 向量化：返回 chunk 数、耗时、模型名、维度、增量跳过数。

    写只落沙盒索引文件（默认 .sandbox/index.sqlite，已被 .gitignore 覆盖）；
    按文件 hash 增量，只重算变更篇；模型/维度变化自动全量重建。
    """
    vault = get_vault_dir()
    db = index_path()
    try:
        result = rebuild_index(
            vault,
            db_path=db,
            embedder=embedding.make_embedder(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    clear_dirty_marker(db)
    return result.as_dict()


def run_search(q: str, k: int = 5, mode: str = "hybrid") -> dict:
    """检索核心（REST /search 与 MCP search_memories 共用）：参数校验后调用检索层。"""
    if not q.strip():
        raise ValueError("查询文本不能为空")
    if mode not in ("hybrid", "vector", "keyword"):
        raise ValueError(f"不支持的检索模式：{mode}（可选 hybrid/vector/keyword）")
    if not 1 <= k <= 50:
        raise ValueError("k 必须在 1-50 之间")
    db = index_path()
    if not db.is_file():
        raise ValueError("索引尚未建立，请先 POST /index/rebuild")
    refresh_if_dirty(get_vault_dir(), db_path=db)
    embedder = None if mode == "keyword" else embedding.make_embedder()
    try:
        return search_index(db, q, k=k, mode=mode, embedder=embedder)
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError(str(exc)) from exc


@app.get("/search")
def get_search(
    q: str = Query(..., min_length=1, description="查询文本"),
    k: int = Query(default=5, ge=1, le=50, description="返回条数"),
    mode: Literal["hybrid", "vector", "keyword"] = Query(
        default="hybrid", description="检索模式：hybrid（RRF 融合 + 保鲜降权）/ vector / keyword"
    ),
) -> dict:
    """三模式检索：返回 chunk 列表（路径、标题链、片段、layer、verified、两路名次、融合分、冲突标注）。"""
    try:
        return run_search(q, k=k, mode=mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class AskRequest(BaseModel):
    """POST /ask 请求体：q 必填，k 为 hybrid 检索条数（默认 5）。"""

    q: str = Field(..., min_length=1, description="问题文本")
    k: int = Field(default=5, ge=1, le=20, description="送入回答的检索片段条数（1-20）")


def run_ask(q: str, k: int = 5) -> dict:
    """问答核心（REST /ask 与 MCP ask_memory 共用）：参数校验后调用问答层。"""
    query = q.strip()
    if not query:
        raise ValueError("查询文本不能为空")
    if not 1 <= k <= 20:
        raise ValueError("k 必须在 1-20 之间")
    db = index_path()
    if not db.is_file():
        raise ValueError("索引尚未建立，请先 POST /index/rebuild")
    refresh_if_dirty(get_vault_dir(), db_path=db)
    try:
        return answer_question(db, query, k=k, embedder=embedding.make_embedder())
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError(str(exc)) from exc


@app.post("/ask")
def post_ask(req: AskRequest) -> dict:
    """问答接口：hybrid 检索 + 有依据回答（带引用）；未配置/失败时摘录式降级。

    返回 answer、citations（编号与回答引用对应）、conflict 冲突提示、
    low_confidence 与 mode（llm / extractive）。low_confidence 时确定性拒答，不调用 LLM。
    LLM 配置走 MEMLAYERS_LLM_BASE_URL / MEMLAYERS_LLM_MODEL / MEMLAYERS_LLM_API_KEY（可选）。
    """
    try:
        return run_ask(req.q, k=req.k)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- M13 段1：摄入任务（先审后入；任务与候选存沙盒目录，approve 才落盘） ----------


class IngestRequest(BaseModel):
    """POST /ingest 请求体：url / text / media_file 三选一，title 可选。"""

    url: str | None = Field(
        default=None, description="网页或音视频链接（http/https），与 text/media_file 三选一"
    )
    text: str | None = Field(default=None, description="直接投喂的文本，与 url/media_file 三选一")
    media_file: str | None = Field(
        default=None,
        description="本地音视频文件名（放在 .sandbox/ingest/inbox/ 下，不含路径），跳过下载直接转写",
    )
    title: str | None = Field(default=None, description="可选标题，覆盖提炼出的标题")


def _ingest_or_http(task_id: str) -> dict:
    """按 id 读任务；不存在/非法 id 映射成 HTTP 错误（404/400）。"""
    try:
        return ingest.load_task(task_id)
    except ingest.IngestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _ingest_save_or_http(task: dict) -> dict:
    try:
        ingest.save_task(task)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"任务保存失败：{exc}") from exc
    return task


@app.post("/ingest")
def post_ingest(req: IngestRequest) -> dict:
    """建摄入任务，默认不落盘记忆库。

    - 文本/网页档同步执行（execution=sync）：抓取/提炼/预检完成后返回 status=pending；
    - 音视频档异步执行（execution=async）：只做输入校验并立即返回 status=running、
      current_stage/worker_pid，下载/抽音频/转录/提炼/预检在后台线程跑，用 GET /ingest/{id}
      轮询 current_stage/stages/elapsed_ms，完成变 pending（待审）或 failed（error 带 stage/code/hint）。
    url 抓取失败返回明确错误与降级提示（类型/网络/过大/无正文，不静默）；
    提炼 LLM 走 MEMLAYERS_LLM_*，未配置或失败降级摘录式（mode=extractive）。
    """
    vault = get_vault_dir()
    try:
        return ingest.create_ingest(
            text=req.text,
            url=req.url,
            media_file=req.media_file,
            title=req.title,
            vault=vault,
        )
    except ingest.IngestError as exc:
        failed = getattr(exc, "task", None)
        if failed:
            raise HTTPException(
                status_code=exc.status_code,
                detail={
                    "message": exc.message,
                    "task_id": failed.get("id"),
                    "status": failed.get("status"),
                    "stage": getattr(exc, "stage", None),
                    "code": getattr(exc, "code", None),
                    "hint": getattr(exc, "hint", None),
                    "stages": failed.get("stages"),
                    "error": failed.get("error"),
                },
            ) from exc
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@app.get("/ingest")
def get_ingest_list(
    status: Literal["running", "pending", "approved", "discarded", "failed"] | None = Query(
        default=None,
        description="按状态筛选：running/pending/approved/discarded/failed，省略返回全部",
    ),
) -> dict:
    """待审/失败/运行中列表：摘要含模式、相似/冲突计数、媒体耗时、错误阶段；running 带 current_stage 与 elapsed_ms。"""
    tasks = ingest.list_tasks(status=status)
    return {
        "status": status,
        "count": len(tasks),
        "items": [ingest.task_summary(t) for t in tasks],
    }


@app.get("/ingest/{task_id}")
def get_ingest_detail(task_id: str) -> dict:
    """任务详情：轮询入口。running 任务带 current_stage/stages/elapsed_ms；完成后是候选与预检；失败带 error/降级提示。"""
    return _ingest_or_http(task_id)


def approve_ingest(task_id: str) -> dict:
    """审核通过：在写锁内走 run_feed(apply=True) 落沙盒；未落盘（如 L0 满）保持 pending 返回 409。"""
    with write_lock():
        task = _ingest_or_http(task_id)
        if task.get("status") == "running":
            raise HTTPException(
                status_code=409,
                detail="任务仍在后台执行（status=running），请先轮询 GET /ingest/{id} 等其变为 pending 或 failed",
            )
        if task.get("status") != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"任务状态为 {task.get('status')}，仅 pending 可 approve",
            )
        draft = task.get("draft") or {}
        feed = run_feed(draft.get("content") or "", title=draft.get("title"), apply=True)
        if not feed.get("applied"):
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "未落盘（任务保持 pending，可处理后重试或 discard）",
                    "feed": feed,
                },
            )
        now = ingest.now_iso()
        task["status"] = "approved"
        task["updated_at"] = now
        task["approval"] = {
            "approved_at": now,
            "written_path": feed.get("written_path"),
            "feed": feed,
        }
        return _ingest_save_or_http(task)


@app.post("/ingest/{task_id}/approve")
def post_ingest_approve(task_id: str) -> dict:
    """审核通过并落盘沙盒（复用 /feed 判定与写锁；源 vault 只读，reset 可恢复）。"""
    return approve_ingest(task_id)


def discard_ingest(task_id: str) -> dict:
    """丢弃待审任务：只改任务状态为 discarded，不写记忆库（REST 与 CLI 共用）。"""
    with write_lock():
        task = _ingest_or_http(task_id)
        if task.get("status") == "running":
            raise HTTPException(
                status_code=409,
                detail="任务仍在后台执行（status=running），请先轮询 GET /ingest/{id} 等其变为 pending 或 failed",
            )
        if task.get("status") != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"任务状态为 {task.get('status')}，仅 pending 可 discard",
            )
        now = ingest.now_iso()
        task["status"] = "discarded"
        task["updated_at"] = now
        task["discard"] = {"discarded_at": now}
        return _ingest_save_or_http(task)


@app.post("/ingest/{task_id}/discard")
def post_ingest_discard(task_id: str) -> dict:
    """丢弃待审任务：只改任务状态为 discarded，不写记忆库。"""
    return discard_ingest(task_id)


@app.get("/health")
def health() -> JSONResponse:
    """连通性探针。"""
    return JSONResponse({"status": "ok"})


# ---------- M4 段1：前端静态托管（单页无构建；API 路由先注册，优先于静态挂载匹配） ----------

_FRONTEND_DIR = _REPO_ROOT / "frontend"
app.mount(
    "/",
    StaticFiles(directory=_FRONTEND_DIR, html=True, check_dir=False),
    name="frontend",
)


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    enforce_startup_security()
    host = os.environ.get("MEMLAYERS_HOST", "127.0.0.1")
    port = int(os.environ.get("MEMLAYERS_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
