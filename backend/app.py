"""M3 后端 API：FastAPI 骨架（段1：/layers 与 /memories）。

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

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from .parser import Layer, MemoryEntry, parse_vault

# L0 字符硬上限，与 vendor/amk.py 的 DEFAULT_LIMIT、KERNEL.md 口径一致
L0_CHAR_LIMIT = 2200

# 仓库根目录（backend/ 的上一级）
_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_VAULT = _REPO_ROOT / "sample-vault"

app = FastAPI(
    title="MemLayers API",
    version="0.1.0",
    description="分层记忆治理后端：四层概览与条目列表（只读 sample-vault）",
)


def get_vault_dir() -> Path:
    """读取 vault 路径；每次请求现读环境变量，方便测试覆盖。"""
    raw = os.environ.get("MEMLAYERS_VAULT")
    return Path(raw).expanduser() if raw else _DEFAULT_VAULT


def _load_entries(today: date | None = None) -> list[MemoryEntry]:
    """按当前时间现算 freshness 的解析结果。"""
    return parse_vault(get_vault_dir(), today=today or date.today())


def _chars_of(entry: MemoryEntry) -> int:
    """字符占用口径：去 frontmatter 后的正文 strip 长度，与 amk 的 usage 一致。"""
    return len(entry.content.strip())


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
    """四层概览：每层条目数、字符占用，L0 额外返回上限与占用率。"""
    entries = _load_entries()
    layers = []
    for layer in Layer:
        items = [e for e in entries if e.layer == layer]
        chars = sum(_chars_of(e) for e in items)
        row = {"layer": layer.value, "count": len(items), "chars": chars}
        if layer == Layer.L0:
            row["limit"] = L0_CHAR_LIMIT
            row["usage_rate"] = round(chars / L0_CHAR_LIMIT, 4)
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


@app.get("/health")
def health() -> JSONResponse:
    """连通性探针。"""
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    host = os.environ.get("MEMLAYERS_HOST", "127.0.0.1")
    port = int(os.environ.get("MEMLAYERS_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
