"""M3 段4 dream 归并：冲突检测 + 改写原句（纯规划，IO 只在读沙盒；写入由 app.py 负责）。

归并口径（与 docs/M3-后端API设计.md 一致）：
- 冲突判定：同主题两条条目的「可判定值」不一致即冲突，值类型包括端口、版本号、
  日期、价格/金额、IP/主机名；每条只认同一类型下的单个取值（多值即跳过，宁漏勿错杀），
  且值必须带明确上下文（关键词 / 货币符号 / v 前缀 / IP 字面量等），不把正文里裸露的
  数字、年份、小数当值。新旧按 verified 较新者为准（verified 相同/缺失时，显式传入按
  「旧→新」顺序，自动检测按遍历顺序）。
- 改写原句不留补丁：整行替换旧值，并去掉行内的补丁性括号注释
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
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .parser import Layer, MemoryEntry, parse_vault

# 可判定值类型（一对比对命中多类时取靠前类型；同类型多值不参与自动检测）
KIND_ORDER = ("port", "version", "date", "price", "host")
KIND_LABELS = {
    "port": "端口",
    "version": "版本",
    "date": "日期",
    "price": "价格",
    "host": "主机",
}

# 端口值提取（按顺序匹配，返回去重后的出现顺序）
# 注意：空隔只用 [ \t]*，绝不能跨行（否则「…端口\n2026-12」会把年份当端口）
_PORT_PATTERNS = [
    re.compile(r"(?:端口|port)[ \t]*(?:号)?[ \t]*(?:为|是|改为|改走|用|[:：])?[ \t]*(\d{2,5})", re.I),
    re.compile(r"(?<!\d)(\d{2,5})[ \t]*(?:号)?[ \t]*(?:端口|port)", re.I),
    re.compile(r"(?:localhost|127\.0\.0\.1):(\d{2,5})", re.I),
    re.compile(r"(?<![\d:]):(\d{4,5})\b"),
]

# 版本号：必须有「版本/version/ver」标注，或 v 前缀（v1.2.3），避免把 0.6、14B 这类数字当版本
_VERSION_PATTERNS = [
    re.compile(
        r"(?:版本(?:号)?|version|ver)[ \t]*(?:为|是|改为|升级到|升到|更新到|升为|[:：])?[ \t]*"
        r"(v?\d+(?:\.\d+){1,3})",
        re.I,
    ),
    re.compile(r"(?<![\w.])(v\d+(?:\.\d+){1,3})(?![\w.])", re.I),
]

# 日期：必须有日期语义标注（日期/截止/到期/上线/发布/生效/开始/deadline）
_DATE_TOKEN = (
    r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日|\d{4}[-/]\d{1,2})"
)
_DATE_PATTERNS = [
    re.compile(
        r"(?:日期|时间|截止(?:日期)?|到期(?:日期|日)?|有效期|上线(?:日期|日)?|发布(?:日期|日)?|"
        r"生效(?:日期|日)?|开始(?:日期|日)?|deadline|due)"
        r"[ \t]*(?:为|是|改为|定在|定于|至|到|[:：])?[ \t]*" + _DATE_TOKEN,
        re.I,
    ),
]

# 价格/金额：必须带货币符号或货币单位（¥199、2500 元、$29.9/月、2 万元）；
# 只有「成本/价格+裸数字」的写法不收（宁漏，避免把「成本 3 个月」这类数字当金额）
_PRICE_PERIOD = r"(?:[ \t]*/[ \t]*(?:月|年|次))?"
_PRICE_AMOUNT = (
    r"(?:[¥￥$][ \t]*\d[\d,]*(?:\.\d+)?(?:[ \t]*(?:万|千))?"
    r"|\d[\d,]*(?:\.\d+)?(?:[ \t]*(?:万|千))?[ \t]*(?:元|块|美元|美金|USD|CNY|RMB))"
)
_PRICE_PATTERNS = [
    re.compile(r"(" + _PRICE_AMOUNT + _PRICE_PERIOD + r")", re.I),
]

# IP/主机名：IPv4 字面量直接认；域名/localhost 必须带主机语义标注（主机/host/域名/地址/IP）
_IPV4_RE = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])")
_HOST_TOKEN = r"(localhost|(?:\d{1,3}\.){3}\d{1,3}|(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,})"
_HOST_PATTERNS = [
    re.compile(
        r"(?:主机(?:名)?|hostname|host|域名|domain|服务器地址|服务地址|ip[ \t]*地址|IP)"
        r"[ \t]*(?:为|是|改为|改到|换成|[:：])?[ \t]*" + _HOST_TOKEN,
        re.I,
    ),
]

# 行内补丁性括号注释（改写原句时整段去掉，不留补丁）
_PATCH_NOTE_RE = re.compile(
    r"[（(][^）)]*(?:旧记录|旧值|旧端口|待.{0,8}(?:归并|修正|更新|确认|处理)|已停用|已废弃|补丁|TODO)[^）)]*[）)]",
    re.I,
)

_VERIFIED_LINE_RE = re.compile(r"^(\s*verified\s*:\s*)(.*?)(\s*)$")
_CJK_BIGRAM_RE = re.compile(r"[\u4e00-\u9fff]{2}")
_ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,}")


@dataclass(frozen=True)
class TypedValue:
    """一个可判定值：raw 是原文片段（用于整句替换与展示），norm 是归一化比较键。"""

    kind: str
    raw: str
    norm: str


def _norm_version(raw: str) -> str:
    return raw.strip().lower().lstrip("v")


def _norm_date(raw: str) -> str:
    nums = re.findall(r"\d+", raw)
    year, month = int(nums[0]), int(nums[1])
    if len(nums) >= 3:
        return f"{year:04d}-{month:02d}-{int(nums[2]):02d}"
    return f"{year:04d}-{month:02d}"


def _norm_price(raw: str) -> str:
    """金额归一：币种 + 数值（万/千换算）+ 周期；同义写法不误判为冲突。"""
    s = raw.replace(",", "").strip()
    currency = "USD" if re.search(r"[$＄]|美元|美金|USD", s, re.I) else "CNY"
    period = ""
    m = re.search(r"/[ \t]*(月|年|次)", s)
    if m:
        period = {"月": "M", "年": "Y", "次": "T"}[m.group(1)]
    num = re.search(r"\d+(?:\.\d+)?", s)
    mult = Decimal(1)
    if "万" in s:
        mult = Decimal(10000)
    elif "千" in s:
        mult = Decimal(1000)
    try:
        amount = Decimal(num.group(0)) * mult
    except (AttributeError, InvalidOperation):
        return s.lower()
    normalized = format(amount.normalize(), "f")
    return f"{currency}:{normalized}" + (f":{period}" if period else "")


def _norm_host(raw: str) -> str:
    return raw.strip().lower().rstrip(".")


def _norm_port(raw: str) -> str:
    return raw


_KIND_EXTRACTORS = {
    "port": (_PORT_PATTERNS, _norm_port),
    "version": (_VERSION_PATTERNS, _norm_version),
    "date": (_DATE_PATTERNS, _norm_date),
    "price": (_PRICE_PATTERNS, _norm_price),
    "host": (_HOST_PATTERNS, _norm_host),
}


def _valid_ipv4(value: str) -> bool:
    try:
        return all(0 <= int(part) <= 255 for part in value.split("."))
    except ValueError:
        return False


def extract_values(text: str) -> dict[str, list[TypedValue]]:
    """按类型提取文本里的可判定值（按出现顺序、同类型同 norm 去重、保留首次 raw）。"""
    hits: dict[str, list[tuple[int, TypedValue]]] = {kind: [] for kind in KIND_ORDER}
    for kind in KIND_ORDER:
        patterns, norm_fn = _KIND_EXTRACTORS[kind]
        for pattern in patterns:
            for m in pattern.finditer(text):
                raw = m.group(1)
                if kind == "host" and re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", raw) and not _valid_ipv4(raw):
                    continue
                hits[kind].append((m.start(1), TypedValue(kind, raw, norm_fn(raw))))
        if kind == "host":
            # 裸 IPv4 无标注也认（字面量唯一）；带标注的已由 _HOST_PATTERNS 收过
            for m in _IPV4_RE.finditer(text):
                raw = m.group(1)
                if _valid_ipv4(raw):
                    hits[kind].append((m.start(1), TypedValue(kind, raw, _norm_host(raw))))

    result: dict[str, list[TypedValue]] = {}
    for kind in KIND_ORDER:
        seen: set[str] = set()
        ordered: list[TypedValue] = []
        for _, value in sorted(hits[kind], key=lambda item: item[0]):
            if value.norm in seen:
                continue
            seen.add(value.norm)
            ordered.append(value)
        result[kind] = ordered
    return result


def ports_of(text: str) -> list[str]:
    """按出现顺序提取文本里的端口值（去重）。"""
    return [v.raw for v in extract_values(text)["port"]]


def values_of_kind(text: str, kind: str) -> list[TypedValue]:
    """取某一类型的所有可判定值（端口/版本/日期/价格/主机）。"""
    return extract_values(text).get(kind, [])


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
    """改写原句：替换旧值 + 去掉补丁性括号注释，不留补丁说明。"""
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


def _single_value(values: dict[str, list[TypedValue]], kind: str) -> TypedValue | None:
    """同类型恰好只有一个取值才可比较（多值跳过，避免把多条事实混作一条比对）。"""
    items = values.get(kind) or []
    return items[0] if len(items) == 1 else None


def _auto_conflict(
    old_v: dict[str, list[TypedValue]], new_v: dict[str, list[TypedValue]]
) -> tuple[str, TypedValue, TypedValue] | None:
    """自动口径：同类型「单值对单值」且 norm 不同才算冲突；按 KIND_ORDER 取首个命中类型。"""
    for kind in KIND_ORDER:
        a, b = _single_value(old_v, kind), _single_value(new_v, kind)
        if a is not None and b is not None and a.norm != b.norm:
            return kind, a, b
    return None


def _explicit_conflict(
    old: MemoryEntry, new: MemoryEntry
) -> tuple[str, TypedValue, TypedValue] | None:
    """显式口径：对每个类型比较双方取值集合，首个集合不一致的类型即冲突（各取首个值）。"""
    old_v, new_v = extract_values(old.content), extract_values(new.content)
    for kind in KIND_ORDER:
        a_list, b_list = old_v.get(kind) or [], new_v.get(kind) or []
        if not a_list or not b_list:
            continue
        if {v.norm for v in a_list} == {v.norm for v in b_list}:
            continue
        return kind, a_list[0], b_list[0]
    return None


def _no_conflict_warning(old: MemoryEntry, new: MemoryEntry) -> str:
    """没有可判定冲突时说明原因（无值 / 同类型值一致）。"""
    old_v, new_v = extract_values(old.content), extract_values(new.content)
    common = [k for k in KIND_ORDER if (old_v.get(k) or []) and (new_v.get(k) or [])]
    if not common:
        return f"条目 {old.id} 或 {new.id} 未提取到可比值（端口/版本/日期/价格/主机），跳过"
    kind = common[0]
    return (
        f"条目 {old.id} 与 {new.id} 的{KIND_LABELS[kind]}值一致"
        f"（{old_v[kind][0].raw}），无冲突"
    )


def _conflict_entries(
    entries: list[MemoryEntry], ids: list[str] | None
) -> tuple[list[tuple[MemoryEntry, MemoryEntry, str | None]], list[str], str]:
    """找出待归并的冲突对：显式 ids 或自动扫描 L0/L1 同主题可判定值冲突。

    自动检测只取同类型「单值」条目两两比对（端口/版本/日期/价格/主机），
    主题词重合 >=2 才判冲突；同一对命中多类型时按 KIND_ORDER 只记一次。
    """
    warnings: list[str] = []
    by_id = {e.id: e for e in entries}
    pairs: list[tuple[MemoryEntry, MemoryEntry, str | None]] = []

    if ids is not None:
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise KeyError(missing[0])
        pairs.append((by_id[ids[0]], by_id[ids[1]], None))
        return pairs, warnings, "explicit"

    # 自动检测：只看 L0/L1；每条预先提取各类值，避免 O(n²) 重复扫描文本
    candidates = [
        (e, extract_values(e.content))
        for e in entries
        if e.layer in (Layer.L0, Layer.L1)
    ]
    for i in range(len(candidates)):
        for j in range(i + 1, len(candidates)):
            old, old_v = candidates[i]
            new, new_v = candidates[j]
            found = _auto_conflict(old_v, new_v)
            if found is None:
                continue
            if _topic_overlap(old, new) < 2:
                continue
            pairs.append((old, new, found[0]))
    return pairs, warnings, "auto"


def detect_conflicts(entries: list[MemoryEntry]) -> list[tuple[MemoryEntry, MemoryEntry, str]]:
    """自动检测 L0/L1 同主题冲突对及类型（与 /dream/preview 自动口径一致），只读不写盘。"""
    pairs, _, _ = _conflict_entries(entries, None)
    return [(a, b, kind or "port") for a, b, kind in pairs]


def detect_conflict_pairs(entries: list[MemoryEntry]) -> list[tuple[MemoryEntry, MemoryEntry]]:
    """自动检测 L0/L1 同主题冲突对（与 /dream/preview 自动口径一致），只读不写盘。"""
    return [(a, b) for a, b, _ in detect_conflicts(entries)]


def pick_old_new(a: MemoryEntry, b: MemoryEntry) -> tuple[MemoryEntry, MemoryEntry]:
    """冲突对判新旧：verified 较新者为新；相同/缺失时按传入顺序（a 旧 b 新）。"""
    return _pick_old_new(a, b)


# ---------- 语义型冲突候选检测（检索标注用，误报控制优先） ----------
# 与单值冲突（端口/版本/日期/价格/主机）并存，只输出「候选」供检索标注：
# - 同主题：主题词重合 >= SEMANTIC_TOPIC_MIN；
# - 同键对立：两条目共享一个具名键（技术标识符或引号内术语），一侧从句为负向
#   （停用/弃用/不再/不要加），另一侧从句为正向（当前/实际使用/默认已带），且各自纯对立；
# - 跨条目指代：对立从句需提及对方条目标题主题词，否则视为擦边提及不标注（误报控制优先）；
# - 排除 L3 归档、会话记录、快照、用户画像、索引/变更日志等历史或汇总类条目；
# - verified 不同时以较新者为 preferred；verified 相同（或一方缺失不参与）时以
#   宣告停用/改动（负向）的一方为 preferred。
SEMANTIC_TOPIC_MIN = 4
SEMANTIC_KIND = "semantic"

_SEMANTIC_ASCII_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{3,}")
_SEMANTIC_QUOTE_RE = re.compile(r"[`「『“\"]([^`」』”\"\n]{2,40})[`」』”\"]")
_SEMANTIC_ASCII_TITLE_RE = re.compile(r"[a-z][a-z0-9]{2,}")
_SEMANTIC_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_SEMANTIC_STOP_KEYS = frozenset(
    """the and for with are was were this that from into your you can not but use used using all any has have its
    http https www com org net html json yaml true false none null readme markdown obsidian hermes windows linux
    python bash shell power git github repo file files data test tests build install update default config note
    notes text list item step steps result results output input query search index cache status error warning info
    support version name title tags link links date time page line code lines doc docs tool tools skill skills
    agent agents model models local server servers memory vault plugin plugins source target run runs running
    times 2026 2025 2024 2027 set bin path node npm cron gateway dream patch commit main read ref curl url api
    key token failed prompt active available default_model auto type call chat provider fallback profile launch
    master facts verified verify length restart bench grep push scratch terminal powershell""".split()
)
_SEMANTIC_EXCLUDE_PARTS = ("session-notes/", "context-snapshots/", "user-profiles/", "archive/")
_SEMANTIC_META_NAMES = frozenset({"index.md", "changelog.md"})
# 负向（停用/弃用）与正向（当前在用）表述的预编译匹配（位置邻近判定，避免按 key 编译正则拖慢查询）
_SEMANTIC_CEASE_RE = re.compile(r"不再|已停用|已停止|已停|停用|已弃用|弃用|已废弃|废弃|已下线|下线|作废|淘汰")
_SEMANTIC_DIRECTIVE_RE = re.compile(r"(?:不要|禁止|别|勿)[ ]*(?:加|用|使用|开|开启|装)")
_SEMANTIC_STRONG_AFF_RE = re.compile(
    r"当前|目前|实际|推荐|首选|使用|采用|启用|开启|已带|已开|已配|已接入|正在用|继续用"
)
_SEMANTIC_DEFAULT_RE = re.compile(r"默认")
_SEMANTIC_AFTER_AFF_RE = re.compile(
    r"默认|当前|目前|实际|推荐|首选|使用|采用|启用|开启|已带|已开|已配|正在用|命中|正常"
)


def _semantic_key_spans(clause_lower: str) -> list[tuple[str, int, int]]:
    """从句内提取候选键及其位置范围（英文标识符 / 引号内术语）。"""
    spans: list[tuple[str, int, int]] = []
    for m in _SEMANTIC_ASCII_KEY_RE.finditer(clause_lower):
        raw = m.group(0)
        tok = raw.strip(".-_")
        if len(tok) < 4 or tok in _SEMANTIC_STOP_KEYS:
            continue
        lead = len(raw) - len(raw.lstrip(".-_"))
        spans.append((tok, m.start() + lead, m.end() - (len(raw) - len(raw.rstrip(".-_")))))
    for m in _SEMANTIC_QUOTE_RE.finditer(clause_lower):
        tok = m.group(1).strip()
        if (
            2 <= len(tok) <= 30
            and re.search(r"[A-Za-z\u4e00-\u9fff]", tok)
            and tok not in _SEMANTIC_STOP_KEYS
        ):
            spans.append((tok, m.start(1), m.end(1)))
    return spans


def semantic_key_tokens(text: str) -> set[str]:
    """语义冲突候选的键：英文技术标识符 + 引号/反引号内术语（长度受限、去通用词）。"""
    keys: set[str] = set()
    for m in _SEMANTIC_ASCII_KEY_RE.finditer(text or ""):
        tok = m.group(0).strip(".-_").lower()
        if len(tok) >= 4 and tok not in _SEMANTIC_STOP_KEYS:
            keys.add(tok)
    for m in _SEMANTIC_QUOTE_RE.finditer(text or ""):
        tok = m.group(1).strip().lower()
        if (
            2 <= len(tok) <= 30
            and re.search(r"[A-Za-z\u4e00-\u9fff]", tok)
            and tok not in _SEMANTIC_STOP_KEYS
        ):
            keys.add(tok)
    return keys


def _semantic_title_tokens(entry: MemoryEntry) -> set[str]:
    """条目标题主题词：文件名主干 + 首个标题的英文词与中文二字组。"""
    stem = Path(entry.path).stem
    text = f"{stem} {entry.title or ''}".lower()
    toks = set(_SEMANTIC_ASCII_TITLE_RE.findall(text))
    for run in _SEMANTIC_CJK_RE.findall(text):
        toks.update(run[i : i + 2] for i in range(len(run) - 1))
    return {t for t in toks if len(t) >= 2 and t not in _SEMANTIC_STOP_KEYS}


def _semantic_clauses(text: str) -> list[str]:
    return [c.strip() for c in re.split(r"[。！？；;\n]", text or "") if c.strip()]


def _semantic_profile(content: str) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """单条目语义画像：按共享键累积负向/正向从句（每条目只扫一遍，位置邻近判定）。"""
    neg: dict[str, list[str]] = {}
    aff: dict[str, list[str]] = {}
    for clause in _semantic_clauses(content):
        low = clause.lower()
        cease = [(m.start(), m.end()) for m in _SEMANTIC_CEASE_RE.finditer(low)]
        directive = [(m.start(), m.end()) for m in _SEMANTIC_DIRECTIVE_RE.finditer(low)]
        strong = [(m.start(), m.end()) for m in _SEMANTIC_STRONG_AFF_RE.finditer(low)]
        default = [(m.start(), m.end()) for m in _SEMANTIC_DEFAULT_RE.finditer(low)]
        after = [(m.start(), m.end()) for m in _SEMANTIC_AFTER_AFF_RE.finditer(low)]
        for key, ks, ke in _semantic_key_spans(low):
            is_neg = any(
                (0 <= ks - e <= 10) or (0 <= s - ke <= 10) for s, e in cease
            ) or any(0 <= ks - e <= 20 for s, e in directive)
            is_aff = (
                any((0 <= ks - e <= 20) or (0 <= s - ke <= 12) for s, e in strong)
                or any(0 <= ks - e <= 10 for s, e in default)
                or any(0 <= s - ke <= 12 for s, e in after)
            )
            if is_neg:
                neg.setdefault(key, []).append(clause)
            if is_aff:
                aff.setdefault(key, []).append(clause)
    return neg, aff


SEMANTIC_PROFILE_VERSION = "1"


@dataclass
class SemanticProfile:
    """单条目语义画像：主题词 / 具名键 / 标题主题词 / 正负从句（可持久化进索引）。"""

    title_tokens: frozenset[str]
    keywords: frozenset[str]
    keys: frozenset[str]
    neg: dict[str, list[str]]
    aff: dict[str, list[str]]


def build_semantic_profile(entry: MemoryEntry) -> SemanticProfile:
    """按条目正文现算语义画像（与 detect_semantic_conflicts 同口径）。"""
    neg, aff = _semantic_profile(entry.content)
    return SemanticProfile(
        title_tokens=frozenset(_semantic_title_tokens(entry)),
        keywords=frozenset(_keywords(entry.content)),
        keys=frozenset(semantic_key_tokens(entry.content)),
        neg=neg,
        aff=aff,
    )


def semantic_profile_to_dict(profile: SemanticProfile) -> dict:
    """画像转可 JSON 序列化 dict（列表排序，落库稳定）。"""
    return {
        "title_tokens": sorted(profile.title_tokens),
        "keywords": sorted(profile.keywords),
        "keys": sorted(profile.keys),
        "neg": {k: list(profile.neg[k]) for k in sorted(profile.neg)},
        "aff": {k: list(profile.aff[k]) for k in sorted(profile.aff)},
    }


def semantic_profile_from_dict(data: dict) -> SemanticProfile:
    """从落库 JSON dict 还原画像（字段缺失按空处理，不报错）。"""
    return SemanticProfile(
        title_tokens=frozenset(data.get("title_tokens") or []),
        keywords=frozenset(data.get("keywords") or []),
        keys=frozenset(data.get("keys") or []),
        neg={str(k): list(v) for k, v in (data.get("neg") or {}).items()},
        aff={str(k): list(v) for k, v in (data.get("aff") or {}).items()},
    )


def _semantic_excluded(entry: MemoryEntry) -> bool:
    """语义冲突候选不取归档/会话/快照/画像/索引与变更日志等历史或汇总条目。"""
    if entry.layer == Layer.L3:
        return True
    if Path(entry.path).name in _SEMANTIC_META_NAMES:
        return True
    posix = entry.path.replace("\\", "/")
    return any(part in posix for part in _SEMANTIC_EXCLUDE_PARTS)


def semantic_candidate(entry: MemoryEntry) -> bool:
    """条目是否参与语义冲突候选（有 verified 且不在归档/会话/画像等排除范围）。"""
    return not _semantic_excluded(entry) and entry.verified is not None


def detect_semantic_conflicts(
    entries: list[MemoryEntry],
    focus_ids: set[str] | list[str] | None = None,
    profiles: dict[str, SemanticProfile] | None = None,
) -> list[tuple[MemoryEntry, MemoryEntry, str]]:
    """语义型冲突候选（只读）。返回 (old, new, "semantic")，new 为 preferred。

    ``focus_ids`` 非空时只比对至少一方命中的条目对（检索时只需给 top-k 补对立面，
    避免全库两两扫描拖慢查询延迟）。

    ``profiles`` 非空时直接使用预计算画像（键为条目 id / 路径），不再读条目正文；
    缺失某一篇时自动对该篇降级现算，不报错。
    """
    focus = set(focus_ids) if focus_ids is not None else None
    usable = [e for e in entries if not _semantic_excluded(e) and e.verified]
    if not usable:
        return []
    precomputed = profiles or {}
    keysets: dict[int, set[str]] = {}
    keywords: dict[int, set[str]] = {}
    titles: dict[int, set[str]] = {}
    for e in usable:
        p = precomputed.get(e.id) or precomputed.get(e.path)
        keysets[id(e)] = set(p.keys) if p is not None else semantic_key_tokens(e.content)
        keywords[id(e)] = set(p.keywords) if p is not None else _keywords(e.content)
        titles[id(e)] = set(p.title_tokens) if p is not None else _semantic_title_tokens(e)
    profile_cache: dict[int, tuple[dict[str, list[str]], dict[str, list[str]]]] = {}
    focus_key_sets: dict[int, set[str]] = {}

    def profile(entry: MemoryEntry) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        cached = profile_cache.get(id(entry))
        if cached is not None:
            return cached
        p = precomputed.get(entry.id) or precomputed.get(entry.path)
        if p is not None:
            cached = (p.neg, p.aff)
        else:
            cached = _semantic_profile(entry.content)
        profile_cache[id(entry)] = cached
        return cached

    if focus is not None:
        for entry in usable:
            if entry.id in focus:
                prof = profile(entry)
                focus_key_sets[id(entry)] = set(prof[0]) | set(prof[1])

    pairs: list[tuple[MemoryEntry, MemoryEntry, str]] = []
    for i in range(len(usable)):
        a = usable[i]
        for j in range(i + 1, len(usable)):
            b = usable[j]
            if focus is not None:
                if a.id not in focus and b.id not in focus:
                    continue
            if len(keywords[id(a)] & keywords[id(b)]) < SEMANTIC_TOPIC_MIN:
                continue
            shared = keysets[id(a)] & keysets[id(b)]
            if not shared:
                continue
            if focus is not None:
                # 预筛：共享键必须命中焦点条目自身出现过的正/负向键，否则无需构建对方画像
                focus_entry = a if a.id in focus else b
                if not (shared & focus_key_sets[id(focus_entry)]):
                    continue
            pa_neg, pa_aff = profile(a)
            pb_neg, pb_aff = profile(b)
            # 纯对立：一侧只有负向从句、另一侧只有正向从句（同一键不得两侧都出现相反表述）
            a_pure_neg = set(pa_neg) - set(pa_aff)
            a_pure_aff = set(pa_aff) - set(pa_neg)
            b_pure_neg = set(pb_neg) - set(pb_aff)
            b_pure_aff = set(pb_aff) - set(pb_neg)
            direct_a = sorted(shared & a_pure_neg & b_pure_aff)
            direct_b = sorted(shared & b_pure_neg & a_pure_aff)
            if direct_a and direct_b:
                continue  # 双向互相矛盾，存疑不标（误报控制）
            if not direct_a and not direct_b:
                continue
            direction = "a_neg_b_aff" if direct_a else "b_neg_a_aff"
            hit_keys = direct_a or direct_b
            cross = 0
            for key in hit_keys:
                if direction == "a_neg_b_aff":
                    aff_text = " ".join(pb_aff[key]).lower()
                    neg_text = " ".join(pa_neg[key]).lower()
                    cross += sum(1 for t in titles[id(a)] if t in aff_text)
                    cross += sum(1 for t in titles[id(b)] if t in neg_text)
                else:
                    aff_text = " ".join(pa_aff[key]).lower()
                    neg_text = " ".join(pb_neg[key]).lower()
                    cross += sum(1 for t in titles[id(b)] if t in aff_text)
                    cross += sum(1 for t in titles[id(a)] if t in neg_text)
            if cross < 1:
                continue
            if a.verified and b.verified and a.verified != b.verified:
                old, new = _pick_old_new(a, b)
            else:
                # verified 相同：以宣告停用/改动（负向从句）的一方为 preferred
                neg_entry = a if direction == "a_neg_b_aff" else b
                aff_entry = b if neg_entry is a else a
                old, new = aff_entry, neg_entry
            pairs.append((old, new, SEMANTIC_KIND))
    return pairs


def build_plan(vault: Path, ids: list[str] | None = None) -> DreamPlan:
    """读 vault 生成归并预览（不写盘）。ids 为空则自动检测冲突对。"""
    entries = parse_vault(vault)
    pair_list, warnings, mode = _conflict_entries(entries, ids)
    plan = DreamPlan(mode=mode, warnings=warnings)

    # 按目标文件累积改写后的文本（同一文件多条改写顺序执行）
    before_map: dict[str, str] = {}
    work_map: dict[str, str] = {}
    rewrites_by_file: dict[str, list[Rewrite]] = {}

    for entry_a, entry_b, auto_kind in pair_list:
        old, new = _pick_old_new(entry_a, entry_b)
        found: tuple[str, TypedValue, TypedValue] | None
        if auto_kind is not None:
            old_tv = _single_value(extract_values(old.content), auto_kind)
            new_tv = _single_value(extract_values(new.content), auto_kind)
            found = (auto_kind, old_tv, new_tv) if old_tv and new_tv else None
        else:
            found = _explicit_conflict(old, new)
        if found is None or found[1].norm == found[2].norm:
            plan.warnings.append(_no_conflict_warning(old, new))
            continue

        kind, old_tv, new_tv = found
        old_value, new_value = old_tv.raw, new_tv.raw
        label = KIND_LABELS[kind]
        plan.conflicts.append(
            {
                "old_id": old.id,
                "new_id": new.id,
                "kind": kind,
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
            f"{label}冲突：{old.id} 记 {old_value}，{new.id} 记 {new_value}；"
            f"以 verified 更新的 {new.id} 为准，改写原句为「{new_sentence.strip()}」不留补丁。"
        )
        rewrite = Rewrite(
            target_id=old.id,
            source_id=new.id,
            kind=kind,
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

    覆盖冲突对、每条改写方案（原句/新句/值类型/旧值/新值/行号/verified）以及受影响文件的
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
