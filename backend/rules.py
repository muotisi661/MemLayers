"""M3 段3 投喂判定规则引擎 v1（纯函数，无 IO；预留后续切换 LLM 的接口位）。

规则顺序与 docs/M3-后端API设计.md 一致，命中即停：
1. 易腐值（端口 / IP / 版本号 / 价格 / 日期型状态）→ L1 facts，volatility=state，保鲜 30 天
2. 约束 / 偏好（祈使词）→ L0 候选（kernel/KERNEL.md）
3. 流程 / 步骤 → L1 procedures，volatility=stable
4. 长文（>800 字）或含链接与出处 → L2 references
5. 其余一句话事实 → L1 facts，volatility=external，保鲜 90 天
6. 判不了（空、过短、疑问句、无有效文字）→ inbox 待归并
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

# 阈值与保鲜期（与设计文档一致）
LONG_TEXT_CHARS = 800
SHELF_LIFE_STATE = 30
SHELF_LIFE_EXTERNAL = 90
MIN_FACT_CHARS = 8

# 规则 1：易腐值
_PORT_RE = re.compile(r"(端口|\bport\b|localhost:\d{2,5}|https?://\S+:\d{2,5}|(?<!\d):\d{4,5}\b)", re.I)
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_VERSION_RE = re.compile(r"(\bv?\d+\.\d+(?:\.\d+)?\b|版本号?|v\d+\b)", re.I)
_PRICE_RE = re.compile(r"([¥￥$]\s?\d|\d+\s?(?:元|块钱|美元)|价格|收费|费用|定价|报价)")
_DATE_STATE_RE = re.compile(r"(截止|到期|有效期|过期时间|失效时间|deadline|截至)", re.I)
# 已记录查法的线索（理由里提示）
_CHECK_METHOD_RE = re.compile(r"(查法|查看方式|校验|curl\s|http://|https://)", re.I)

# 规则 2：约束 / 偏好祈使
_CONSTRAINT_RE = re.compile(
    r"(不要|必须|优先|以后都|一律|禁止|务必|切勿|不得|别再|以后别|永远|总是|始终|只能|应当|偏好|习惯|避免"
    r"|\bmust\b|\bnever\b|\balways\b|\bprefer\b|\bshould\b|\bdon't\b|\bdo not\b)",
    re.I,
)

# 规则 3：流程 / 步骤
_PROCEDURE_RE = re.compile(r"(先.{0,40}?再|步骤|流程|第一步|接着|然后|依次|最后再|之后再)")
_NUMBERED_RE = re.compile(r"(?m)^\s*\d+[.、)）]\s*\S")

# 规则 4：长文 / 资料
_URL_RE = re.compile(r"https?://\S+", re.I)
_SOURCE_RE = re.compile(r"(来源|出处|参考|reference|source|引自|作者|原帖)", re.I)

# 有效文字（至少一个字母、数字或汉字）
_MEANINGFUL_RE = re.compile(r"[\w\u4e00-\u9fff]")

# 规则命中后的固定落点
KERNEL_PATH = "kernel/KERNEL.md"
FACTS_DIR = "memory/facts"
PROCEDURES_DIR = "memory/procedures"
REFERENCES_DIR = "references"
INBOX_DIR = "inbox"


@dataclass
class Decision:
    """一次投喂判定的结果（不含写入）。"""

    layer: str  # L0 / L1 / L2 / inbox
    kind: str  # kernel / facts / procedures / references / inbox
    rule: str  # perishable / constraint / procedure / longform / one_line_fact / unclassifiable
    reason: str
    volatility: str | None = None
    shelf_life_days: int | None = None
    target_path: str | None = None
    tags: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    is_l0_candidate: bool = False


def slugify(text: str, title: str | None = None) -> str:
    """生成安全的文件名 slug（中文保留，其他符号折叠为 -，空则用内容哈希）。"""
    base = (title or "").strip() or " ".join(text.split()[:10])
    base = re.sub(r"https?://\S+", " ", base)  # 链接不参与文件名
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "-", base, flags=re.UNICODE).strip("-").lower()
    cleaned = cleaned[:24].strip("-")
    if not cleaned:
        cleaned = "note-" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]
    return cleaned


def _compact_len(text: str) -> int:
    """非空白字符数（长文阈值与最小事实长度都按这个口径）。"""
    return len(re.sub(r"\s+", "", text))


def _is_question(text: str) -> bool:
    t = text.strip()
    return t.endswith(("?", "？")) or t.endswith("吗")


def _inbox(content: str, reason: str, title: str | None = None) -> Decision:
    return Decision(
        layer="inbox",
        kind="inbox",
        rule="unclassifiable",
        reason=f"判不了：{reason}，进 inbox 待归并，不硬塞层。",
        target_path=f"{INBOX_DIR}/{slugify(content or 'empty', title)}.md",
        tags=["inbox"],
    )


def classify(content: str, title: str | None = None) -> Decision:
    """按规则顺序判定一条投喂内容，命中即停；不打日志、不写盘。"""
    raw = (content or "").strip()
    if not raw or not _MEANINGFUL_RE.search(raw):
        return _inbox(raw, "内容为空或没有有效文字，缺少可判定的事实主体", title)
    if _is_question(raw):
        return _inbox(raw, "是疑问句，缺少待记录的陈述性事实", title)

    # 规则 1：易腐值 → L1 facts / volatility=state / 保鲜 30 天
    hits = []
    if _PORT_RE.search(raw):
        hits.append("端口")
    if _IP_RE.search(raw):
        hits.append("IP")
    if _VERSION_RE.search(raw):
        hits.append("版本号")
    if _PRICE_RE.search(raw):
        hits.append("价格")
    if _DATE_STATE_RE.search(raw):
        hits.append("日期状态")
    if hits:
        check_note = (
            "已附查法（只记查法不记值）" if _CHECK_METHOD_RE.search(raw) else "未记录查法，建议补查法（只记查法不记值）"
        )
        slug = slugify(raw, title)
        return Decision(
            layer="L1",
            kind="facts",
            rule="perishable",
            reason=(
                f"命中易腐值规则：检测到{'、'.join(hits)}，归 L1 facts（volatility=state，保鲜 {SHELF_LIFE_STATE} 天）；"
                f"{check_note}。"
            ),
            volatility="state",
            shelf_life_days=SHELF_LIFE_STATE,
            target_path=f"{FACTS_DIR}/{slug}.md",
            tags=["fact"],
        )

    # 规则 2：约束 / 偏好祈使 → L0 候选（不自动挤）
    m = _CONSTRAINT_RE.search(raw)
    if m:
        return Decision(
            layer="L0",
            kind="kernel",
            rule="constraint",
            reason=(
                f"命中约束/偏好规则：检测到祈使词「{m.group(1)}」，归 L0 候选（{KERNEL_PATH}）；"
                f"L0 满时只返回挤掉建议（占用最大且最久未验证），不自动挤。"
            ),
            target_path=KERNEL_PATH,
            tags=["kernel", "constraint"],
            is_l0_candidate=True,
        )

    # 规则 3：流程 / 步骤 → L1 procedures / volatility=stable
    numbered = _NUMBERED_RE.findall(raw)
    m = _PROCEDURE_RE.search(raw)
    if m or len(numbered) >= 2:
        hit_desc = f"步骤链「{m.group(1)}」" if m else f"编号步骤 {len(numbered)} 条"
        slug = slugify(raw, title)
        return Decision(
            layer="L1",
            kind="procedures",
            rule="procedure",
            reason=f"命中流程/步骤规则：检测到{hit_desc}，归 L1 procedures（volatility=stable）。",
            volatility="stable",
            target_path=f"{PROCEDURES_DIR}/{slug}.md",
            tags=["procedure"],
        )

    # 规则 4：长文 >800 字，或含链接与出处 → L2 references
    chars = _compact_len(raw)
    has_link = bool(_URL_RE.search(raw)) and bool(_SOURCE_RE.search(raw))
    if chars > LONG_TEXT_CHARS or has_link:
        why = f"正文 {chars} 字 > {LONG_TEXT_CHARS}" if chars > LONG_TEXT_CHARS else "含链接与出处"
        slug = slugify(raw, title)
        return Decision(
            layer="L2",
            kind="references",
            rule="longform",
            reason=f"命中长文/资料规则：{why}，归 L2 references（{REFERENCES_DIR}/，索引层不存全文）。",
            volatility="stable",
            target_path=f"{REFERENCES_DIR}/{slug}.md",
            tags=["reference"],
        )

    # 规则 5：其余一句话事实 → L1 facts / volatility=external / 保鲜 90 天
    if chars < MIN_FACT_CHARS:
        return _inbox(raw, f"内容过短（{chars} 字 < {MIN_FACT_CHARS}），缺少可判定的事实主体", title)
    slug = slugify(raw, title)
    return Decision(
        layer="L1",
        kind="facts",
        rule="one_line_fact",
        reason=(
            f"命中一句话事实规则：归 L1 facts（volatility=external，保鲜 {SHELF_LIFE_EXTERNAL} 天）。"
        ),
        volatility="external",
        shelf_life_days=SHELF_LIFE_EXTERNAL,
        target_path=f"{FACTS_DIR}/{slug}.md",
        tags=["fact"],
    )
