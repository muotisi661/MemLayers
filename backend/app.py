"""M3 后端 API：FastAPI 骨架（段1+段2）。

只读解析 vault（默认 sample-vault），解析器复用 backend/parser.py，不改变其口径。
环境变量：
- MEMLAYERS_VAULT：vault 根目录，默认仓库内 sample-vault
- MEMLAYERS_HOST / MEMLAYERS_PORT：uvicorn 监听地址，默认 127.0.0.1:8000
启动：python -m backend.app 或 uvicorn backend.app:app
"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from .parser import Layer, MemoryEntry, parse_vault

# L0 子项字符硬上限，与 vendor/amk.py 的 DEFAULT_LIMIT、DEFAULT_USER_LIMIT 口径一致
L0_KERNEL_LIMIT = 2200  # kernel/KERNEL.md
L0_USER_LIMIT = 1375  # kernel/user.md
L0_CHAR_LIMIT = L0_KERNEL_LIMIT  # 兼容段1导出的常量名

# 仓库根目录（backend/ 的上一级）
_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_VAULT = _REPO_ROOT / "sample-vault"

app = FastAPI(
    title="MemLayers API",
    version="0.2.0",
    description="分层记忆治理后端：四层概览、条目列表/详情与时间轴保鲜（只读 sample-vault）",
)


def get_vault_dir() -> Path:
    """读取 vault 路径；每次请求现读环境变量，方便测试覆盖。"""
    raw = os.environ.get("MEMLAYERS_VAULT")
    return Path(raw).expanduser() if raw else _DEFAULT_VAULT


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


@app.get("/health")
def health() -> JSONResponse:
    """连通性探针。"""
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    host = os.environ.get("MEMLAYERS_HOST", "127.0.0.1")
    port = int(os.environ.get("MEMLAYERS_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
