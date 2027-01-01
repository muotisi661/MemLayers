"""M6 段2 检索：三模式（hybrid/vector/keyword）融合、保鲜降权、冲突标注、无依据降级。

口径（M6 设计文档 §4-§6）：
- 融合：Reciprocal Rank Fusion，k=30（M7 段2 扫描选定），只用两路名次不用原始分；
- 保鲜降权：最终分 = RRF 分 × 系数，fresh 1.0 / aging 0.9 / stale 0.85 /
  missing 1.0 且标注缺 verified；freshness 按请求日现算，不落盘；
- layer 不参与排序，只随结果返回；
- 冲突对：同主题不同值（v1 复用 dream 的端口冲突口径）同时进 top-k 时，
  每条都保留，标 conflict_group 与 preferred（verified 较新者）；
- 无依据降级：top-1 证据不足时 low_confidence=true，不硬凑；
  阈值已用公开评估集无依据题校准一次（2026-12-31，依据见 docs/eval-log.md）。
- M7 段1 第二道拒答判定：查询内容字符覆盖率（top-k 正文 + 全库正文双低）低于阈值也判
  low_confidence，拦截「实体命中但所问属性不在库内」的无依据题。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from .dream import detect_conflicts, pick_old_new
from .embedding import Embedder
from .indexer import connect
from .parser import Layer, MemoryEntry, freshness_of
from .tokenize import fts_query, tokenize

MODES = ("hybrid", "vector", "keyword")

RRF_K = 30

# 保鲜降权系数（M7 段2 参数扫描选定，全表与依据见 docs/eval-log.md）
FRESHNESS_FACTORS = {"fresh": 1.0, "aging": 0.9, "stale": 0.85, "missing": 1.0}

# 无依据降级阈值（2026-12-31 按 RRF k=30 / stale 0.85 尺度重校，依据见 docs/eval-log.md）：
# 无依据题与支持题分数区间重叠时，以「不误拒 25 道支持题」为上界取阈值
# （hybrid 支持题 top-1 最低 0.054839 F04 → 阈值 0.054；keyword 最低 0.027419 F04 → 0.027）
# vector 距离阈值不受 RRF k 影响，复核后维持 0.558（F04 最大距离 0.558）
LOW_CONFIDENCE_HYBRID_MIN_SCORE = 0.054
LOW_CONFIDENCE_KEYWORD_MIN_SCORE = 0.027
LOW_CONFIDENCE_VECTOR_MAX_DISTANCE = 0.558

# M7 段1 查询覆盖率判定（第二道判定，与上面分数阈值是 OR 关系，任一触发即 low_confidence）：
# 解决「实体命中（林小满）但所问属性不在库内（银行卡号/生日/手机号）」的误放。
# 口径：查询切 tokenize 口径的 bigram/字母数字串，丢弃含虚词疑问词的 token；
# 内容字符只有在所属 token 命中正文时才算覆盖；覆盖率 = 覆盖字符数 / 内容字符总数。
# 两道覆盖率都低才判 low_confidence：
#   query_coverage   = 内容字符在返回的 top-k chunk 正文里的覆盖率（返回证据是否覆盖查询）；
#   library_coverage = 内容字符在索引全部 chunk 正文里的覆盖率（所问内容是否在库内）。
# top-k 正文是库内正文子集，query_coverage 恒 <= library_coverage，所以双低等价于全库覆盖率低；
# 保留两道分别回显，用于区分「库内根本没有」与「库内有但排序没召回」（后者不拒答，避免误拒支持题）。
COVERAGE_MIN = 0.65

# 虚词 / 疑问词字符：不参与覆盖率分母，避免「的/是/什么/多少/哪」拉低正常支持题覆盖率
_COVERAGE_STOP_CHARS = frozenset(
    "的是了吗呢哪什么多少几怎如何谁啊吧呀哦嘛请问请把被和与及或就都还也很太在有个这那为以于对从到将之其"
)

SNIPPET_CHARS = 200

# 候选池倍率：两路各取 max(k*5, 50) 条再融合，避免保鲜降权换序后 top-k 缺候选
CANDIDATE_FACTOR = 5
CANDIDATE_MIN = 50


def thresholds() -> dict:
    """返回无依据降级阈值（分数阈值 + M7 覆盖率阈值，接口回显用）。"""
    return {
        "hybrid_min_score": LOW_CONFIDENCE_HYBRID_MIN_SCORE,
        "keyword_min_score": LOW_CONFIDENCE_KEYWORD_MIN_SCORE,
        "vector_max_distance": LOW_CONFIDENCE_VECTOR_MAX_DISTANCE,
        "coverage_min": COVERAGE_MIN,
        "note": "已用公开评估集无依据题校准（2026-12-31 按 RRF k=30/stale 0.85 重校，docs/eval-log.md）；"
        "coverage_min 为 M7 段1 新增查询覆盖率判定阈值（与分数阈值 OR）",
    }


def content_tokens(query: str) -> list[str]:
    """覆盖率查询侧切分：复用 tokenize 口径，去掉含虚词/疑问词字符的 token。"""
    seen: set[str] = set()
    tokens: list[str] = []
    for tok in tokenize(query or ""):
        if tok in seen or any(ch in _COVERAGE_STOP_CHARS for ch in tok):
            continue
        seen.add(tok)
        tokens.append(tok)
    return tokens


def coverage_ratio(query: str, text: str) -> tuple[float, list[str]]:
    """查询内容字符覆盖率：字符只在所属 token 命中正文时算覆盖。

    返回 (覆盖率, 未覆盖内容字符列表)；查询无内容 token 时覆盖率记 1.0（不触发拒答）。
    """
    tokens = content_tokens(query)
    chars = list(dict.fromkeys(ch for tok in tokens for ch in tok))
    if not chars:
        return 1.0, []
    blob = (text or "").lower()
    covered: set[str] = set()
    for tok in tokens:
        if tok in blob:
            covered.update(tok)
    uncovered = [ch for ch in chars if ch not in covered]
    return round((len(chars) - len(uncovered)) / len(chars), 4), uncovered


def _snippet(text: str, limit: int = SNIPPET_CHARS) -> str:
    """片段：空白折叠后截断到 limit 字符。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _fts_candidates(conn, query: str, limit: int) -> dict[int, int]:
    """关键词路：bigram 切分后 FTS5 MATCH，按 BM25 排序返回 {rowid: 名次}（1-based）。"""
    expr = fts_query(query)
    if not expr:
        return {}
    rows = conn.execute(
        "SELECT rowid, bm25(chunks_fts) AS s FROM chunks_fts"
        " WHERE chunks_fts MATCH ? ORDER BY s, rowid LIMIT ?",
        (expr, limit),
    ).fetchall()
    return {int(rowid): rank for rank, (rowid, _) in enumerate(rows, start=1)}


def _vector_candidates(conn, embedder: Embedder, query: str, limit: int) -> tuple[dict[int, int], dict[int, float]]:
    """向量路：查询向量 kNN，按 cosine 距离升序返回 {rowid: 名次} 与 {rowid: 距离}。"""
    import sqlite_vec

    q_vec = embedder.embed([query])[0]
    blob = sqlite_vec.serialize_float32(q_vec)
    rows = conn.execute(
        "SELECT rowid, distance FROM vec_chunks WHERE embedding MATCH ? AND k = ?",
        (blob, limit),
    ).fetchall()
    ordered = sorted(rows, key=lambda r: (r[1], r[0]))
    ranks = {int(rowid): rank for rank, (rowid, _) in enumerate(ordered, start=1)}
    distances = {int(rowid): float(dist) for rowid, dist in ordered}
    return ranks, distances


def _mark_conflicts(conn, items: list[dict]) -> None:
    """冲突对标注：仅当冲突双方都出现在本次结果里才标注，不删任何一条。

    冲突检测复用 dream 自动口径（L0/L1 同主题同类型单值不同值：端口/版本/日期/价格/主机），
    数据来源是索引里同路径的全部 chunk 拼回正文，保证与索引状态一致。
    """
    present_paths = {it["path"] for it in items}
    if len(present_paths) < 2:
        return
    rows = conn.execute(
        "SELECT path, text, layer, verified, tags, title_chain FROM chunks ORDER BY path, ordinal"
    ).fetchall()
    grouped: dict[str, dict] = {}
    for path, text, layer, verified, tags, title_chain in rows:
        g = grouped.setdefault(
            path,
            {"texts": [], "layer": layer, "verified": verified, "tags": tags, "titles": title_chain},
        )
        g["texts"].append(text)

    entries: list[MemoryEntry] = []
    for path, g in grouped.items():
        try:
            layer = Layer(g["layer"])
            verified = date.fromisoformat(g["verified"]) if g["verified"] else None
            tags = json.loads(g["tags"])
            titles = json.loads(g["titles"])
        except (ValueError, TypeError):
            continue
        entries.append(
            MemoryEntry(
                id=path,
                layer=layer,
                path=path,
                title=titles[-1] if titles else path,
                tags=tags,
                verified=verified,
                content="\n".join(g["texts"]),
            )
        )

    for a, b, kind in detect_conflicts(entries):
        if a.id not in present_paths or b.id not in present_paths:
            continue
        old, new = pick_old_new(a, b)
        group = f"{kind}:{old.id}->{new.id}"
        for it in items:
            if it["path"] == old.id:
                it["conflict_group"] = group
                it["preferred"] = False
                it["conflict_with"] = new.id
            elif it["path"] == new.id:
                it["conflict_group"] = group
                it["preferred"] = True
                it["conflict_with"] = old.id


def search_index(
    db_path: Path,
    query: str,
    k: int = 5,
    mode: str = "hybrid",
    embedder: Embedder | None = None,
    today: date | None = None,
) -> dict:
    """按模式检索沙盒索引，返回 chunk 列表与 low_confidence。"""
    if mode not in MODES:
        raise ValueError(f"不支持的检索模式：{mode}（可选 {'/'.join(MODES)}）")
    db = Path(db_path)
    if not db.is_file():
        raise FileNotFoundError("索引尚未建立")
    today = today or date.today()

    conn = connect(db)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        if mode in ("vector", "hybrid"):
            if embedder is None:
                raise ValueError(f"{mode} 模式需要 embedding 模型")
            if (
                meta.get("embedding_model") != embedder.model_name
                or meta.get("embedding_dim") != str(embedder.dim)
            ):
                raise ValueError(
                    "索引与当前 embedding 模型不一致（索引 "
                    f"{meta.get('embedding_model')}/{meta.get('embedding_dim')}，当前 "
                    f"{embedder.model_name}/{embedder.dim}），请先 POST /index/rebuild"
                )

        pool = max(k * CANDIDATE_FACTOR, CANDIDATE_MIN)
        keyword_rank: dict[int, int] = {}
        vector_rank: dict[int, int] = {}
        vector_distance: dict[int, float] = {}
        if mode in ("hybrid", "keyword"):
            keyword_rank = _fts_candidates(conn, query, pool)
        if mode in ("hybrid", "vector"):
            vector_rank, vector_distance = _vector_candidates(conn, embedder, query, pool)

        candidate_ids = list(dict.fromkeys([*vector_rank, *keyword_rank]))
        if not candidate_ids:
            library_text = "\n".join(r[0] for r in conn.execute("SELECT text FROM chunks").fetchall())
            library_coverage, _ = coverage_ratio(query, library_text)
            return {
                "query": query,
                "k": k,
                "mode": mode,
                "count": 0,
                "results": [],
                "low_confidence": True,
                "low_confidence_reason": "no_hits",
                "query_coverage": 0.0,
                "library_coverage": library_coverage,
                "low_confidence_thresholds": thresholds(),
            }

        placeholders = ",".join("?" * len(candidate_ids))
        rows = conn.execute(
            "SELECT id, path, title_chain, text, layer, verified, tags, ordinal"
            f" FROM chunks WHERE id IN ({placeholders})",
            candidate_ids,
        ).fetchall()
        rows_by_id = {int(r[0]): r for r in rows}

        scored: list[tuple[float, float, int, dict]] = []
        for cid in candidate_ids:
            row = rows_by_id.get(cid)
            if row is None:
                continue
            _, path, title_chain, text, layer, verified, _tags, ordinal = row
            try:
                verified_date = date.fromisoformat(verified) if verified else None
            except ValueError:
                verified_date = None
            fresh = freshness_of(verified_date, today)
            factor = FRESHNESS_FACTORS[fresh.value]
            rrf = 0.0
            if cid in vector_rank:
                rrf += 1.0 / (RRF_K + vector_rank[cid])
            if cid in keyword_rank:
                rrf += 1.0 / (RRF_K + keyword_rank[cid])
            score = rrf * factor
            item = {
                "chunk_id": cid,
                "path": path,
                "ordinal": ordinal,
                "title_chain": json.loads(title_chain),
                "snippet": _snippet(text),
                "layer": layer,
                "verified": verified_date.isoformat() if verified_date else None,
                "verified_missing": verified_date is None,
                "freshness": fresh.value,
                "freshness_factor": factor,
                "vector_rank": vector_rank.get(cid),
                "keyword_rank": keyword_rank.get(cid),
                "vector_distance": round(vector_distance[cid], 4) if cid in vector_distance else None,
                "rrf_score": round(rrf, 6),
                "score": round(score, 6),
                "conflict_group": None,
                "preferred": None,
                "conflict_with": None,
            }
            scored.append((score, rrf, cid, item))

        # 融合分降序；同分按原始 RRF 降序，再按 chunk_id 稳定排序
        scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
        items = [t[3] for t in scored[:k]]

        _mark_conflicts(conn, items)

        # M7 段1 查询覆盖率：top-k 正文覆盖率（返回证据覆盖面）与全库正文覆盖率（库内是否存在）
        top_text = "\n".join(str(rows_by_id[it["chunk_id"]][3]) for it in items)
        library_text = "\n".join(r[0] for r in conn.execute("SELECT text FROM chunks").fetchall())
        query_coverage, uncovered_chars = coverage_ratio(query, top_text)
        library_coverage, _ = coverage_ratio(query, library_text)
    finally:
        conn.close()

    if not items:
        low, reason = True, "no_hits"
    elif mode == "hybrid":
        low = items[0]["score"] < LOW_CONFIDENCE_HYBRID_MIN_SCORE
        reason = "top1_below_threshold" if low else None
    elif mode == "keyword":
        low = items[0]["score"] < LOW_CONFIDENCE_KEYWORD_MIN_SCORE
        reason = "top1_below_threshold" if low else None
    else:
        top_distance = items[0]["vector_distance"]
        low = top_distance is None or top_distance > LOW_CONFIDENCE_VECTOR_MAX_DISTANCE
        reason = "top1_distance_above_threshold" if low else None

    # 第二道判定（OR）：返回证据覆盖不足且库内也没有所问内容 → 判无依据
    if not low and query_coverage < COVERAGE_MIN and library_coverage < COVERAGE_MIN:
        low, reason = True, "coverage_below_threshold"

    return {
        "query": query,
        "k": k,
        "mode": mode,
        "count": len(items),
        "results": items,
        "low_confidence": low,
        "low_confidence_reason": reason,
        "query_coverage": query_coverage,
        "library_coverage": library_coverage,
        "uncovered_chars": uncovered_chars,
        "low_confidence_thresholds": thresholds(),
    }
