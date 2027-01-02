"""M6 段1 切分器：把 MemoryEntry 按 Markdown 标题层级切成 chunk。

口径（M6 设计文档 §2）：
- 复用 M2 parser 的 MemoryEntry；frontmatter 已在 parser 层剥离，不进正文；
- 按 Markdown 标题层级切分，每个 chunk 记录标题链；
- 无标题文档整篇作为一个 chunk；
- 超长段按段落边界二次切，单 chunk 上限 800 字符、相邻 chunk 重叠 80 字符；
- 元数据随 chunk 存：来源路径、标题链、layer、verified、tags、文件 hash。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from .parser import MemoryEntry

CHUNK_MAX_CHARS = 800
CHUNK_OVERLAP = 80

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


@dataclass
class Chunk:
    """一个可检索的正文片段及其元数据。"""

    path: str
    title_chain: list[str] = field(default_factory=list)
    text: str = ""
    layer: str = "L2"
    verified: str | None = None
    tags: list[str] = field(default_factory=list)
    file_hash: str = ""
    ordinal: int = 0


def file_hash(path: Path) -> str:
    """文件内容 sha256（原始字节，含 frontmatter，用于增量判断变更）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


@dataclass
class _Section:
    title_chain: list[str]
    lines: list[str]


def _sections(body: str, fallback_title: str) -> list[_Section]:
    """按标题层级把正文切成若干节（标题行进自身节的正文首行）。"""
    sections: list[_Section] = []
    stack: list[tuple[int, str]] = []
    current = _Section(title_chain=[], lines=[])
    in_fence = False
    fence_marker = ""

    def flush() -> None:
        nonlocal current
        if any(line.strip() for line in current.lines):
            sections.append(current)
        current = _Section(title_chain=[t for _, t in stack], lines=[])

    for line in body.split("\n"):
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            current.lines.append(line)
            continue

        m = None if in_fence else _HEADING_RE.match(line)
        if m:
            flush()
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            current.title_chain = [t for _, t in stack]
            current.lines.append(line)
        else:
            current.lines.append(line)

    flush()
    if not sections:
        return []
    # 首个标题前的前言：标题链回退到文档标题
    if sections and sections[0].title_chain == [] and fallback_title:
        sections[0].title_chain = [fallback_title]
    return sections


def _has_body(lines: list[str]) -> bool:
    """节内除标题行外是否存在正文内容。

    只有标题行（含多级连续标题）的空节不单独成 chunk：它没有可检索正文，却会用
    短标题文本在 BM25/向量路上抢排名并产生「只有父标题链」的引用；其标题仍留在
    子节的 title_chain 里，不丢上下文。
    """
    in_fence = False
    fence_marker = ""
    for line in lines:
        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence = False
            return True
        if in_fence:
            return True
        stripped = line.strip()
        if stripped and not _HEADING_RE.match(line):
            return True
    return False


def _split_long(text: str, max_chars: int = CHUNK_MAX_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """超长文本按段落边界二次切；单段超长则硬切。保证每片 <= max_chars 且相邻重叠。"""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    pieces: list[str] = []
    n = len(text)
    start = 0
    while start < n:
        end = min(start + max_chars, n)
        if end < n:
            # 在窗口后半段找最近的段落边界（空行）
            br = text.rfind("\n\n", start + max_chars // 2, end)
            if br != -1:
                end = br
        piece = text[start:end]
        if end >= n:
            piece = piece.rstrip()
        pieces.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return pieces


def chunk_entry(entry: MemoryEntry, digest: str) -> list[Chunk]:
    """把一条 MemoryEntry 切成 chunk 列表（ordinal 从 0 递增）。"""
    body = entry.content.replace("\r\n", "\n").replace("\r", "\n").strip()
    chunks: list[Chunk] = []
    if not body:
        return chunks

    sections = _sections(body, entry.title)
    if not sections:
        sections = [_Section(title_chain=[entry.title] if entry.title else [], lines=[body])]

    for sec in sections:
        raw = "\n".join(sec.lines).strip()
        if not raw or not _has_body(sec.lines):
            continue
        for piece in _split_long(raw):
            text = piece.strip() if not chunks else piece.rstrip()
            if not text:
                continue
            chunks.append(
                Chunk(
                    path=entry.path,
                    title_chain=list(sec.title_chain),
                    text=text,
                    layer=entry.layer.value,
                    verified=entry.verified.isoformat() if entry.verified else None,
                    tags=list(entry.tags),
                    file_hash=digest,
                    ordinal=len(chunks),
                )
            )
    return chunks
