"""M8 段1 问答后端：/ask 的回答口径、LLM 接入抽象与摘录式降级。

口径（docs/M6-检索层设计.md §5 §6）：
- 检索只走 hybrid（复用 search_index），不改检索参数；
- LLM 走环境变量抽象：MEMLAYERS_LLM_BASE_URL / MEMLAYERS_LLM_MODEL /
  MEMLAYERS_LLM_API_KEY（可选），OpenAI 兼容 /chat/completions；
  未配置或调用失败时摘录式降级（top-k 片段 + 出处，不生成），mode=extractive；
- 回答口径（prompt 与降级文案都落实）：
  1. 只依据检索片段回答并带引用编号出处；
  2. 冲突对命中必须指出冲突并以 preferred（verified 较新）为准；
  3. low_confidence 时明确说不知道并展示最接近出处，不许自由发挥补齐
     （命中 low_confidence 时不调用 LLM，直接确定性拒答）；
  4. stale 来源在回答中标注可能过期。
- 错误信息不回显密钥；LLM 调用异常一律降级，不让 /ask 报 500。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import httpx2

from .embedding import Embedder
from .search import search_index

DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MAX_TOKENS = 512

SYSTEM_PROMPT = """你是 MemLayers 记忆问答助手。必须严格遵守以下规则：
1. 只能依据【检索片段】的内容作答，不得使用片段以外的知识，不得编造或补齐缺失信息。
2. 每个事实句后必须用方括号标注引用编号（如 [1]、[2]），编号只能来自片段列表，且引用要齐全。
3. 若给出【冲突提示】，回答必须明确指出存在冲突，并说明以 preferred（verified 较新）的条目为准，同时指出被取代的条目。
4. 片段标注「可能过期」时，回答中必须注明该信息可能已过期、需复核。
5. 若片段不足以回答问题，直接回答「不知道」并说明缺少哪些依据，不得猜测。
6. 用简洁中文作答。"""


@dataclass
class LLMConfig:
    """LLM 接入配置（只放地址/模型名/可选密钥，不进日志与响应）。"""

    base_url: str
    model: str
    api_key: str | None = None
    timeout: float = DEFAULT_TIMEOUT_S


def llm_config_from_env() -> LLMConfig | None:
    """读环境变量组装 LLM 配置；BASE_URL 或 MODEL 缺任一项视为未配置。"""
    base_url = os.environ.get("MEMLAYERS_LLM_BASE_URL", "").strip()
    model = os.environ.get("MEMLAYERS_LLM_MODEL", "").strip()
    if not base_url or not model:
        return None
    api_key = os.environ.get("MEMLAYERS_LLM_API_KEY", "").strip() or None
    raw_timeout = os.environ.get("MEMLAYERS_LLM_TIMEOUT", "").strip()
    try:
        timeout = float(raw_timeout) if raw_timeout else DEFAULT_TIMEOUT_S
    except ValueError:
        timeout = DEFAULT_TIMEOUT_S
    if timeout <= 0:
        timeout = DEFAULT_TIMEOUT_S
    return LLMConfig(base_url=base_url, model=model, api_key=api_key, timeout=timeout)


def chat_endpoint(base_url: str) -> str:
    """拼 OpenAI 兼容 chat completions 地址：支持 .../v1、.../v1/chat/completions 或裸地址。"""
    base = (base_url or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def chat_completion(
    cfg: LLMConfig,
    messages: list[dict],
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = 0.0,
    client: httpx2.Client | None = None,
) -> str:
    """调用 OpenAI 兼容 chat completions，返回助手文本；失败抛异常由调用方降级。"""
    payload = {
        "model": cfg.model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    url = chat_endpoint(cfg.base_url)
    if client is None:
        with httpx2.Client(timeout=cfg.timeout) as own:
            resp = own.post(url, json=payload, headers=headers)
    else:
        resp = client.post(url, json=payload, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("LLM 响应缺少 choices[0].message.content") from exc
    text = (content or "").strip() if isinstance(content, str) else ""
    if not text:
        raise ValueError("LLM 返回空回答")
    return text


def _citation(n: int, item: dict) -> dict:
    """把检索 chunk 整理成引用条目（编号 n 与 prompt 中的 [n] 一一对应）。"""
    freshness = item.get("freshness")
    return {
        "n": n,
        "chunk_id": item.get("chunk_id"),
        "path": item.get("path"),
        "title_chain": item.get("title_chain") or [],
        "snippet": item.get("snippet") or "",
        "layer": item.get("layer"),
        "verified": item.get("verified"),
        "verified_missing": bool(item.get("verified_missing")),
        "freshness": freshness,
        "stale": freshness == "stale",
        "score": item.get("score"),
        "conflict_group": item.get("conflict_group"),
        "preferred": item.get("preferred"),
        "conflict_with": item.get("conflict_with"),
    }


def collect_conflicts(items: list[dict]) -> dict:
    """汇总本次结果里的冲突组：preferred（verified 较新）与被取代方各取一条代表。"""
    groups: dict[str, dict] = {}
    for it in items:
        group = it.get("conflict_group")
        if not group:
            continue
        slot = groups.setdefault(group, {"group": group, "preferred": None, "superseded": None})
        if it.get("preferred") is True and slot["preferred"] is None:
            slot["preferred"] = it
        elif it.get("preferred") is False and slot["superseded"] is None:
            slot["superseded"] = it

    detail = []
    for group in sorted(groups):
        slot = groups[group]
        pref = slot["preferred"] or {}
        old = slot["superseded"] or {}
        pref_path = pref.get("path")
        old_path = old.get("path")
        pref_verified = pref.get("verified")
        old_verified = old.get("verified")
        note = (
            f"以 {pref_path}（verified {pref_verified or '缺失'}，较新）为准，"
            f"取代 {old_path}（verified {old_verified or '缺失'}）"
            if pref_path
            else "冲突对已标注，但结果里缺少 preferred 条目，请人工复核"
        )
        detail.append(
            {
                "group": group,
                "preferred_path": pref_path,
                "preferred_verified": pref_verified,
                "superseded_path": old_path,
                "superseded_verified": old_verified,
                "note": note,
            }
        )

    if not detail:
        return {"detected": False, "count": 0, "groups": [], "message": None}
    message = "检测到冲突：" + "；".join(f"（{i + 1}）{d['note']}" for i, d in enumerate(detail)) + "。"
    return {"detected": True, "count": len(detail), "groups": detail, "message": message}


def _snippet_body(c: dict) -> str:
    """片段正文用于 prompt / 摘录展示，去掉换行。"""
    return " ".join((c.get("snippet") or "").split())


def _source_label(c: dict) -> str:
    chain = c.get("title_chain") or []
    return " > ".join(chain) if chain else (c.get("path") or "")


def _freshness_note(c: dict) -> str:
    if c.get("stale"):
        return "可能过期（freshness=stale，请复核）"
    if c.get("verified_missing"):
        return "缺少 verified"
    return c.get("freshness") or "unknown"


def build_messages(query: str, citations: list[dict], conflict: dict) -> list[dict]:
    """组装 chat messages：system 口径 + user 问题/冲突提示/编号片段。"""
    if conflict.get("detected"):
        conflict_text = conflict.get("message") or ""
        for g in conflict.get("groups", []):
            conflict_text += (
                f"\n- 冲突组 {g['group']}：preferred={g['preferred_path']}"
                f"（verified {g['preferred_verified'] or '缺失'}），"
                f"被取代={g['superseded_path']}（verified {g['superseded_verified'] or '缺失'}）"
            )
    else:
        conflict_text = "无"

    blocks = []
    for c in citations:
        tags = [_freshness_note(c)]
        if c.get("preferred") is True:
            tags.append(f"冲突·preferred（以此为准，取代 {c.get('conflict_with')}）")
        elif c.get("preferred") is False:
            tags.append(f"冲突·被取代（以 preferred {c.get('conflict_with')} 为准）")
        blocks.append(
            f"[{c['n']}] 标题：{_source_label(c)} ｜ 路径：{c['path']} ｜ 层：{c['layer']} ｜ "
            f"verified：{c.get('verified') or '缺失'} ｜ 标注：{'；'.join(tags)}\n"
            f"正文：{_snippet_body(c)}"
        )

    user = (
        f"【问题】\n{query}\n\n"
        f"【冲突提示】\n{conflict_text}\n\n"
        f"【检索片段】\n" + "\n\n".join(blocks if blocks else ["（无检索片段）"]) + "\n\n"
        "请严格按规则作答，并标注引用编号。"
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _citation_lines(citations: list[dict], with_snippet: bool = True) -> list[str]:
    lines: list[str] = []
    for c in citations:
        head = (
            f"[{c['n']}] {_source_label(c)}（路径：{c['path']}，层：{c['layer']}，"
            f"verified：{c.get('verified') or '缺失'}，保鲜：{_freshness_note(c)}）"
        )
        if c.get("preferred") is True:
            head += f" [冲突·preferred，取代 {c.get('conflict_with')}]"
        elif c.get("preferred") is False:
            head += f" [冲突·被取代，以 {c.get('conflict_with')} 为准]"
        lines.append(head)
        if with_snippet and c.get("snippet"):
            lines.append(f"    {_snippet_body(c)}")
    return lines


def _stale_hint(citations: list[dict]) -> list[str]:
    return [
        f"[{c['n']}] {c['path']}（verified：{c.get('verified') or '缺失'}）"
        for c in citations
        if c.get("stale")
    ]


def extractive_answer(query: str, citations: list[dict], conflict: dict, reason: str) -> str:
    """摘录式降级：不生成，只给 top-k 片段 + 出处，并按口径打冲突/过期提示。"""
    reason_text = {
        "no_llm_config": "未配置 LLM（MEMLAYERS_LLM_BASE_URL / MEMLAYERS_LLM_MODEL），未生成回答",
        "llm_error": "LLM 调用失败，已降级为摘录，未生成回答",
    }.get(reason, f"摘录式降级（{reason}）")
    lines = [f"（{reason_text}；以下仅摘录检索片段与出处）"]
    if conflict.get("detected"):
        lines.append(conflict.get("message") or "检测到冲突。")
    stale = _stale_hint(citations)
    if stale:
        lines.append("可能过期提示：" + "、".join(stale) + " 的信息可能已过期，请复核。")
    lines.append("最接近的出处：")
    lines.extend(_citation_lines(citations))
    if not citations:
        lines.append("（无命中片段）")
    return "\n".join(lines)


def refusal_answer(query: str, citations: list[dict], result: dict, conflict: dict) -> str:
    """low_confidence 确定性拒答：明确说不知道，只展示最接近出处，不补齐不生成。"""
    reason = result.get("low_confidence_reason") or "low_confidence"
    lines = [
        f"不知道：现有记忆中没有足够依据回答该问题（low_confidence，原因：{reason}）。",
        "以下仅列出最接近的出处，供人工判断，不能当作答案依据：",
    ]
    stale = _stale_hint(citations)
    if stale:
        lines.append("可能过期提示：" + "、".join(stale) + " 的信息可能已过期，请复核。")
    lines.extend(_citation_lines(citations))
    if not citations:
        lines.append("（无命中片段）")
    return "\n".join(lines)


def answer_question(
    db_path: Path,
    query: str,
    k: int = 5,
    *,
    embedder: Embedder | None = None,
    today=None,
    llm_config: LLMConfig | None = None,
    llm_caller=None,
) -> dict:
    """问答主流程：hybrid 检索 → 引用/冲突整理 → LLM 或摘录式降级。

    llm_config=None 表示从环境变量现读（未配置则摘录降级）；llm_caller 供测试注入。
    """
    cfg = llm_config if llm_config is not None else llm_config_from_env()
    result = search_index(db_path, query, k=k, mode="hybrid", embedder=embedder, today=today)
    items = result.get("results") or []
    citations = [_citation(i + 1, it) for i, it in enumerate(items)]
    conflict = collect_conflicts(items)
    low = bool(result.get("low_confidence"))

    base = {
        "query": query,
        "k": k,
        "retrieval_mode": "hybrid",
        "citations": citations,
        "conflict": conflict,
        "low_confidence": low,
        "low_confidence_reason": result.get("low_confidence_reason"),
        "query_coverage": result.get("query_coverage"),
        "library_coverage": result.get("library_coverage"),
    }

    if low:
        # 无依据题确定性拒答：不调用 LLM，杜绝自由发挥补齐
        return {
            **base,
            "mode": "extractive",
            "answer": refusal_answer(query, citations, result, conflict),
            "refused": True,
            "degraded": True,
            "degrade_reason": "low_confidence",
            "degrade_detail": None,
        }

    if cfg is None:
        return {
            **base,
            "mode": "extractive",
            "answer": extractive_answer(query, citations, conflict, "no_llm_config"),
            "refused": False,
            "degraded": True,
            "degrade_reason": "no_llm_config",
            "degrade_detail": None,
        }

    caller = llm_caller or chat_completion
    messages = build_messages(query, citations, conflict)
    try:
        text = (caller(cfg, messages) or "").strip()
        if not text:
            raise ValueError("LLM 返回空回答")
    except Exception as exc:  # 任何调用失败都降级，不让 /ask 报 500
        detail = " ".join(str(exc).split())[:200]
        if cfg.api_key:
            detail = detail.replace(cfg.api_key, "***")
        return {
            **base,
            "mode": "extractive",
            "answer": extractive_answer(query, citations, conflict, "llm_error"),
            "refused": False,
            "degraded": True,
            "degrade_reason": "llm_error",
            "degrade_detail": detail or type(exc).__name__,
        }

    return {
        **base,
        "mode": "llm",
        "answer": text,
        "refused": False,
        "degraded": False,
        "degrade_reason": None,
        "degrade_detail": None,
    }
