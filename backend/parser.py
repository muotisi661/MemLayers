"""M2 数据层解析器：把 vault 里的 .md 解析成 MemoryEntry。

零第三方依赖；frontmatter 切分、tags 解析、重复 key 检测复用 vendor 的 amk.py。
所有异常降级为 entry.warnings，不向上抛，保证全量解析不中断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from pathlib import Path

from .vendor import amk

# freshness 分档阈值（与 amk.freshness_report 口径一致：age > 30 / > 90 才升档）
FRESH_MAX_AGE_DAYS = 30
AGING_MAX_AGE_DAYS = 90

# 解析时跳过的目录与文件名
SKIP_DIR_NAMES = {".obsidian"}
SKIP_FILE_NAMES = {"readme.md"}

# verified 必须是严格的 YYYY-MM-DD
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_VERIFIED_LINE_RE = re.compile(r"^verified\s*:\s*(.*)$", re.M)
_TITLE_LINE_RE = re.compile(r"^title\s*:\s*(.+?)\s*$", re.M)
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)


class Layer(str, Enum):
    """记忆分层（按相对 vault 根的路径推导）。"""

    L0 = "L0"  # kernel/
    L1 = "L1"  # memory/
    L2 = "L2"  # index.md 以及 vault 根部的元信息文件
    L3 = "L3"  # archive/


class Freshness(str, Enum):
    """保鲜状态（状态现算，不落盘）。"""

    FRESH = "fresh"  # age <= 30
    AGING = "aging"  # 30 < age <= 90
    STALE = "stale"  # age > 90
    MISSING = "missing"  # 无 verified 或日期解析失败


@dataclass
class MemoryEntry:
    """一条记忆笔记的解析产物。"""

    id: str  # 相对 vault 根的 posix 路径
    layer: Layer
    path: str  # 同 id
    title: str
    tags: list[str] = field(default_factory=list)
    verified: date | None = None
    freshness: Freshness = Freshness.MISSING
    content: str = ""
    warnings: list[str] = field(default_factory=list)


def layer_of(rel_path: Path) -> Layer:
    """按相对路径推导分层。"""
    parts = rel_path.parts
    if parts and parts[0] == "kernel":
        return Layer.L0
    if parts and parts[0] == "memory":
        return Layer.L1
    if parts and parts[0] == "archive":
        return Layer.L3
    # index.md（以及根部的 changelog 之类元信息文件）归 L2
    return Layer.L2


def freshness_of(verified: date | None, today: date) -> Freshness:
    """按 verified 距今计算保鲜档。无 verified 为 missing。"""
    if verified is None:
        return Freshness.MISSING
    age = (today - verified).days
    if age <= FRESH_MAX_AGE_DAYS:
        return Freshness.FRESH
    if age <= AGING_MAX_AGE_DAYS:
        return Freshness.AGING
    return Freshness.STALE


def _title_of(fm_text: str, body: str, stem: str) -> str:
    """title 优先级：frontmatter title → 首个 H1 → 文件名。"""
    m = _TITLE_LINE_RE.search(fm_text)
    if m:
        t = m.group(1).strip().strip("'\"")
        if t:
            return t
    m = _H1_RE.search(body)
    if m:
        t = m.group(1).strip()
        if t:
            return t
    return stem


def _verified_of(fm_text: str, warnings: list[str], today: date) -> date | None:
    """解析 verified；缺失为 None 且不算异常，格式/日期非法/未来日期记 warning。"""
    m = _VERIFIED_LINE_RE.search(fm_text)
    if not m:
        return None
    raw = m.group(1).strip().strip("'\"")
    if not _DATE_RE.fullmatch(raw):
        warnings.append(f"verified 日期格式异常：{raw or '(空)'}")
        return None
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        warnings.append(f"verified 日期无效：{raw}")
        return None
    if parsed > today:
        # 未来日期不算非法，保留日期，仅记 warning 提醒复核
        warnings.append(f"verified 为未来日期：{raw}（晚于 {today.isoformat()}）")
    return parsed


def parse_entry(path: Path, root: Path, today: date | None = None) -> MemoryEntry:
    """解析单条 .md。today 可注入，用于固定保鲜时间轴。"""
    path = Path(path)
    root = Path(root)
    today = today or date.today()
    rel = path.resolve().relative_to(root.resolve())
    rel_id = rel.as_posix()
    warnings: list[str] = []

    text = amk.read_text(path)
    fm_text, body = amk.split_frontmatter(text)

    if fm_text is None:
        # 以 --- 开头但没有闭合的结尾 ---，按未闭合记 warning，正文即全文
        if text.lstrip().startswith("---"):
            warnings.append("frontmatter 未闭合（缺少结尾 ---）")
        fm_text = ""

    tags: list[str] = []
    if fm_text:
        dups = amk.dup_frontmatter_keys(fm_text)
        if dups:
            warnings.append(f"frontmatter 重复键：{', '.join(dups)}")
        tags, tag_problems = amk.parse_tags(fm_text)
        warnings.extend(f"tags：{p}" for p in tag_problems)

    verified = _verified_of(fm_text, warnings, today)
    title = _title_of(fm_text, body, path.stem)

    return MemoryEntry(
        id=rel_id,
        layer=layer_of(rel),
        path=rel_id,
        title=title,
        tags=tags,
        verified=verified,
        freshness=freshness_of(verified, today),
        content=body,
        warnings=warnings,
    )


def parse_vault(root: Path, today: date | None = None) -> list[MemoryEntry]:
    """递归解析 vault 下全部 .md，跳过 .obsidian/ 与 README.md。"""
    root = Path(root)
    today = today or date.today()
    entries: list[MemoryEntry] = []

    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root)
        if any(part in SKIP_DIR_NAMES for part in rel.parts):
            continue
        if path.name.lower() in SKIP_FILE_NAMES:
            continue
        try:
            entries.append(parse_entry(path, root, today=today))
        except Exception as exc:  # 单文件失败不中断全量解析
            entries.append(
                MemoryEntry(
                    id=rel.as_posix(),
                    layer=layer_of(rel),
                    path=rel.as_posix(),
                    title=path.stem,
                    freshness=Freshness.MISSING,
                    warnings=[f"读取失败：{exc}"],
                )
            )

    entries.sort(key=lambda e: e.id)
    return entries
