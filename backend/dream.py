"""M3 段4 dream 归并：冲突检测 + 改写原句（纯规划，IO 只在读沙盒；写入由 app.py 负责）。

归并口径（与 docs/M3-后端API设计.md 一致）：
- 冲突判定 v1：两条条目里的端口值不一致即冲突；新旧按 verified 较新者为准
  （verified 相同/缺失时，显式传入按「旧→新」顺序，自动检测按 id 排序）。
- 改写原句不留补丁：整行替换旧端口值，并去掉行内的补丁性括号注释
  （「旧记录」「待 dream 归并修正」「已停用」等），不追加说明。
- 改写后目标条目的 verified 更新为两者较新日期（frontmatter 同步）。
- 只产出 before/after 文本与 unified diff；是否落盘由 /dream/apply 决定。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .parser import Layer, MemoryEntry, parse_vault

# 端口值提取（按顺序匹配，返回去重后的出现顺序）
# 注意：空隔只用 [ \t]*，绝不能跨行（否则「…端口\n2026-12」会把年份当端口）
_PORT_PATTERNS = [
    re.compile(r"(?:端口|port)[ \t]*(?:号)?[ \t]*(?:为|是|改为|改走|用|[:：])?[ \t]*(\d{2,5})", re.I),
    re.compile(r"(?<!\d)(\d{2,5})[ \t]*(?:号)?[ \t]*(?:端口|port)", re.I),
    re.compile(r"(?:localhost|127\.0\.0\.1):(\d{2,5})", re.I),
    re.compile(r"(?<![\d:]):(\d{4,5})\b"),
]

# 行内补丁性括号注释（改写原句时整段去掉，不留补丁）
_PATCH_NOTE_RE = re.compile(
    r"[（(][^）)]*(?:旧记录|旧值|旧端口|待.{0,8}(?:归并|修正|更新|确认|处理)|已停用|已废弃|补丁|TODO)[^）)]*[）)]",
    re.I,
)

_VERIFIED_LINE_RE = re.compile(r"^(\s*verified\s*:\s*)(.*?)(\s*)$")
_CJK_BIGRAM_RE = re.compile(r"[\u4e00-\u9fff]{2}")
_ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,}")


def ports_of(text: str) -> list[str]:
    """按出现顺序提取文本里的端口值（去重）。"""
    hits: list[tuple[int, str]] = []
    for pattern in _PORT_PATTERNS:
        for m in pattern.finditer(text):
            hits.append((m.start(), m.group(1)))
    seen: set[str] = set()
    result: list[str] = []
    for _, value in sorted(hits, key=lambda x: x[0]):
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _keywords(text: str) -> set[str]:
    """粗粒度主题词：中文二字组 + 英文单词，用于自动检测时判断是否同主题。"""
    words = set(_ASCII_WORD_RE.findall(text.lower()))
    for seg in re.findall(r"[\u4e00-\u9fff]+", text):
        words.update(seg[i : i + 2] for i in range(len(seg) - 1))
    return words


def _topic_overlap(old: MemoryEntry, new: MemoryEntry) -> int:
    """两条条目的主题词重合数（>=2 视为同一主题，避免无关端口误报冲突）。"""
    return len(_keywords(old.content) & _keywords(new.content))


def _split_frontmatter_lines(text: str) -> list[str]:
    """把全文切成带行尾的行，frontmatter 为前 N 行（无则 N=0）。"""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].lstrip().startswith("---"):
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                return lines, idx + 1
    return lines, 0


def _body_line_no(text: str, needle: str) -> int | None:
    """找正文里第一个含 needle 的行号（1-based，跳过 frontmatter）。"""
    lines, fm_end = _split_frontmatter_lines(text)
    for idx in range(fm_end, len(lines)):
        if needle in lines[idx]:
            return idx + 1
    return None


def _rewrite_sentence(old_sentence: str, old_value: str, new_value: str) -> str:
    """改写原句：替换端口值 + 去掉补丁性括号注释，不留补丁说明。"""
    rewritten = old_sentence.replace(old_value, new_value)
    rewritten = _PATCH_NOTE_RE.sub("", rewritten)
    rewritten = re.sub(r"[ \t]{2,}", " ", rewritten)
    return rewritten.rstrip()


def _replace_line(text: str, line_no: int, new_line_no_eol: str) -> str:
    """替换第 line_no 行（1-based），沿用原行尾（LF/CRLF 不串）。"""
    lines = text.splitlines(keepends=True)
    idx = line_no - 1
    original = lines[idx]
    eol = ""
    if original.endswith("\r\n"):
        eol = "\r\n"
    elif original.endswith("\n"):
        eol = "\n"
    lines[idx] = new_line_no_eol + eol
    return "".join(lines)


def _bump_verified(text: str, new_verified: str) -> str:
    """frontmatter 的 verified 改为新日期（沿用原行尾）。"""
    lines, fm_end = _split_frontmatter_lines(text)
    for idx in range(fm_end):
        m = _VERIFIED_LINE_RE.match(lines[idx].rstrip("\r\n"))
        if m:
            eol = "\r\n" if lines[idx].endswith("\r\n") else ("\n" if lines[idx].endswith("\n") else "")
            lines[idx] = f"{m.group(1)}{new_verified}{eol}"
            return "".join(lines)
    return text


@dataclass
class Rewrite:
    """一条冲突的改写方案（旧句 → 新句）。"""

    target_id: str
    source_id: str
    kind: str
    old_value: str
    new_value: str
    line_no: int
    old_sentence: str
    new_sentence: str
    verified_before: str | None
    verified_after: str | None
    reason: str


@dataclass
class PlannedFile:
    """单个受影响文件的改写前后文本与 diff。"""

    path: str
    before_text: str
    after_text: str
    diff: str
    old_sentence: str
    new_sentence: str
    changed_line: int
    rewrites: list[Rewrite] = field(default_factory=list)


@dataclass
class DreamPlan:
    """完整归并预览：冲突对、改写方案、受影响文件。"""

    mode: str
    conflicts: list[dict] = field(default_factory=list)
    rewrites: list[Rewrite] = field(default_factory=list)
    files: list[PlannedFile] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _unified_diff(path: str, before: str, after: str) -> str:
    """生成 LF 口径的 unified diff（避免 CRLF 干扰展示）。"""
    diff = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
        n=2,
    )
    return "\n".join(diff)


def _pick_old_new(
    a: MemoryEntry, b: MemoryEntry
) -> tuple[MemoryEntry, MemoryEntry]:
    """新旧判定：verified 较新者为新；相同/缺失时按传入顺序（a 旧 b 新）。"""
    if a.verified and b.verified and b.verified > a.verified:
        return a, b
    if a.verified and b.verified and a.verified > b.verified:
        return b, a
    return a, b


def _conflict_entries(
    entries: list[MemoryEntry], ids: list[str] | None
) -> tuple[list[tuple[MemoryEntry, MemoryEntry]], list[str], str]:
    """找出待归并的冲突对：显式 ids 或自动扫描 L0/L1 同主题端口冲突。"""
    warnings: list[str] = []
    by_id = {e.id: e for e in entries}
    pairs: list[tuple[MemoryEntry, MemoryEntry]] = []

    if ids is not None:
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise KeyError(missing[0])
        pairs.append((by_id[ids[0]], by_id[ids[1]]))
        return pairs, warnings, "explicit"

    # 自动检测：只看 L0/L1，且单条只记一个端口值，避免无关服务的端口误报
    candidates = []
    for e in entries:
        if e.layer not in (Layer.L0, Layer.L1):
            continue
        ports = ports_of(e.content)
        if len(ports) == 1:
            candidates.append((e, ports[0]))
    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            old, new = candidates[i][0], candidates[j][0]
            old_port, new_port = candidates[i][1], candidates[j][1]
            if old_port == new_port:
                continue
            if _topic_overlap(old, new) < 2:
                continue
            pairs.append((old, new))
    return pairs, warnings, "auto"


def detect_conflict_pairs(entries: list[MemoryEntry]) -> list[tuple[MemoryEntry, MemoryEntry]]:
    """自动检测 L0/L1 同主题端口冲突对（与 /dream/preview 自动口径一致），只读不写盘。"""
    pairs, _, _ = _conflict_entries(entries, None)
    return pairs


def pick_old_new(a: MemoryEntry, b: MemoryEntry) -> tuple[MemoryEntry, MemoryEntry]:
    """冲突对判新旧：verified 较新者为新；相同/缺失时按传入顺序（a 旧 b 新）。"""
    return _pick_old_new(a, b)


def build_plan(vault: Path, ids: list[str] | None = None) -> DreamPlan:
    """读 vault 生成归并预览（不写盘）。ids 为空则自动检测冲突对。"""
    entries = parse_vault(vault)
    pair_list, warnings, mode = _conflict_entries(entries, ids)
    plan = DreamPlan(mode=mode, warnings=warnings)

    # 按目标文件累积改写后的文本（同一文件多条改写顺序执行）
    before_map: dict[str, str] = {}
    work_map: dict[str, str] = {}
    rewrites_by_file: dict[str, list[Rewrite]] = {}

    for entry_a, entry_b in pair_list:
        old, new = _pick_old_new(entry_a, entry_b)
        old_ports = ports_of(old.content)
        new_ports = ports_of(new.content)
        if not old_ports or not new_ports:
            plan.warnings.append(f"条目 {old.id} 或 {new.id} 未提取到端口值，跳过")
            continue
        if set(old_ports) == set(new_ports):
            plan.warnings.append(f"条目 {old.id} 与 {new.id} 端口一致（{old_ports[0]}），无冲突")
            continue

        old_value, new_value = old_ports[0], new_ports[0]
        plan.conflicts.append(
            {
                "old_id": old.id,
                "new_id": new.id,
                "kind": "port",
                "old_value": old_value,
                "new_value": new_value,
            }
        )

        target_path = vault / old.id
        if old.id not in work_map:
            if not target_path.is_file():
                plan.warnings.append(f"目标文件不存在：{old.id}")
                continue
            with target_path.open(encoding="utf-8", newline="") as fh:
                before_map[old.id] = fh.read()
            work_map[old.id] = before_map[old.id]

        text = work_map[old.id]
        line_no = _body_line_no(text, old_value)
        if line_no is None:
            plan.warnings.append(f"{old.id} 正文中未找到旧值 {old_value} 所在行，跳过改写")
            continue

        old_sentence = text.splitlines()[line_no - 1]
        new_sentence = _rewrite_sentence(old_sentence, old_value, new_value)
        text = _replace_line(text, line_no, new_sentence)

        verified_before = old.verified.isoformat() if old.verified else None
        verified_after = verified_before
        if new.verified and (old.verified is None or new.verified > old.verified):
            verified_after = new.verified.isoformat()
            text = _bump_verified(text, verified_after)
        work_map[old.id] = text

        reason = (
            f"端口冲突：{old.id} 记 {old_value}，{new.id} 记 {new_value}；"
            f"以 verified 更新的 {new.id} 为准，改写原句为「{new_sentence.strip()}」不留补丁。"
        )
        rewrite = Rewrite(
            target_id=old.id,
            source_id=new.id,
            kind="port",
            old_value=old_value,
            new_value=new_value,
            line_no=line_no,
            old_sentence=old_sentence.strip(),
            new_sentence=new_sentence.strip(),
            verified_before=verified_before,
            verified_after=verified_after,
            reason=reason,
        )
        plan.rewrites.append(rewrite)
        rewrites_by_file.setdefault(old.id, []).append(rewrite)

    for path, after_text in work_map.items():
        before_text = before_map[path]
        if before_text == after_text:
            continue
        last = rewrites_by_file[path][-1]
        plan.files.append(
            PlannedFile(
                path=path,
                before_text=before_text,
                after_text=after_text,
                diff=_unified_diff(path, before_text, after_text),
                old_sentence=last.old_sentence,
                new_sentence=last.new_sentence,
                changed_line=last.line_no,
                rewrites=rewrites_by_file[path],
            )
        )

    return plan


def plan_fingerprint(plan: DreamPlan) -> str:
    """预览方案指纹（M12）：apply 前重检用，状态与预览不一致即拒绝应用。

    覆盖冲突对、每条改写方案（原句/新句/端口/行号/verified）以及受影响文件的
    改写前后全文哈希：冲突消失、新增、或目标文件内容在预览后被改动都会变。
    不含 warnings 与展示用 diff（均由上述内容确定性派生）。
    """
    payload = {
        "mode": plan.mode,
        "conflicts": plan.conflicts,
        "rewrites": [
            {
                "target_id": r.target_id,
                "source_id": r.source_id,
                "kind": r.kind,
                "old_value": r.old_value,
                "new_value": r.new_value,
                "line": r.line_no,
                "old_sentence": r.old_sentence,
                "new_sentence": r.new_sentence,
                "verified_before": r.verified_before,
                "verified_after": r.verified_after,
            }
            for r in plan.rewrites
        ],
        "files": [
            {
                "path": f.path,
                "before_sha256": hashlib.sha256(f.before_text.encode("utf-8")).hexdigest(),
                "after_sha256": hashlib.sha256(f.after_text.encode("utf-8")).hexdigest(),
            }
            for f in plan.files
        ],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def plan_to_dict(plan: DreamPlan) -> dict:
    """预览接口返回的 JSON 结构（不落盘）；fingerprint 供 apply 前冲突重检。"""
    return {
        "conflict": bool(plan.rewrites),
        "mode": plan.mode,
        "fingerprint": plan_fingerprint(plan),
        "conflicts": plan.conflicts,
        "rewrites": [
            {
                "target_id": r.target_id,
                "source_id": r.source_id,
                "kind": r.kind,
                "old_value": r.old_value,
                "new_value": r.new_value,
                "line": r.line_no,
                "old_sentence": r.old_sentence,
                "new_sentence": r.new_sentence,
                "verified_before": r.verified_before,
                "verified_after": r.verified_after,
                "reason": r.reason,
            }
            for r in plan.rewrites
        ],
        "affected_files": [f.path for f in plan.files],
        "files": [
            {
                "path": f.path,
                "old_sentence": f.old_sentence,
                "new_sentence": f.new_sentence,
                "diff": f.diff,
            }
            for f in plan.files
        ],
        "warnings": list(plan.warnings),
        "applied": False,
    }


def snippet_after(planned: PlannedFile, context: int = 2) -> str:
    """apply 回执用的改后片段：改动行及其上下各 context 行。"""
    lines = planned.after_text.splitlines()
    idx = max(0, planned.changed_line - 1)
    start = max(0, idx - context)
    end = min(len(lines), idx + context + 1)
    return "\n".join(lines[start:end])
