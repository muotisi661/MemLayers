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
import sqlite3
from datetime import date
from pathlib import Path

from .dream import (
    SemanticProfile,
    build_semantic_profile,
    detect_conflicts,
    detect_semantic_conflicts,
    pick_old_new,
    semantic_candidate,
    semantic_profile_from_dict,
)
from .embedding import Embedder
from .indexer import connect
from .parser import Layer, MemoryEntry, freshness_of
from .tokenize import fts_query, tokenize

MODES = ("hybrid", "vector", "keyword")

RRF_K = 30

# 保鲜降权系数（M7 段2 参数扫描选定，全表与依据见 docs/eval-log.md）
FRESHNESS_FACTORS = {"fresh": 1.0, "aging": 0.9, "stale": 0.85, "missing": 1.0}

# 无依据降级阈值（2027-01-01 用公开集 + 真实库私有集分数分布复核，依据见 docs/eval-log.md）：
# 公开集与私有集都出现「支持题最低分 vs 无依据题最高分」区间重叠，以「不误拒支持题」为上界取阈值。
# hybrid：公开集支持题最低 0.054839（F04），私有集支持题最低 0.048538、误拒 2 题（0.048538/0.049043）；
#   阈值取公开+私有支持题最低分下方三位小数 → 0.048（公开 N27 0.032258 仍低于阈值，拒答率不变；
#   私有 2 道支持题恢复，其余无依据题仍由覆盖率/分数拦截）。
# keyword：公开集支持题最低 0.027419（F04），私有集支持题均 0.032258 无误拒 → 维持 0.027。
# vector 距离阈值不受 RRF k 影响，公开集最大支持距离 0.558（F04）、私有集 0.3825，维持 0.558。
LOW_CONFIDENCE_HYBRID_MIN_SCORE = 0.048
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

# 标题链覆盖加权（轻量字段权重，不引入重排模型）：查询内容字符在条目 title_chain
# 里的覆盖率越高，最终分乘 (1 + 权重×覆盖率)；上限 1.5 倍。真实库子节 chunk 缺祖先
# 标题词，问法提到父标题时会被同文件父/兄弟节抢排名，标题链命中可把引用拉回正确节。
TITLE_BOOST_WEIGHT = 0.5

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
        "note": "已用公开评估集 + 真实库私有集分数/覆盖率分布校准复核（2027-01-01，docs/eval-log.md）；"
        "coverage_min 为 M7 段1 新增查询覆盖率判定阈值（与分数阈值 OR），复核后维持 0.65",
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
    return coverage_ratio_tokens(content_tokens(query), text)


def coverage_ratio_tokens(tokens: list[str], text: str) -> tuple[float, list[str]]:
    """同 coverage_ratio，但接受已切好的 content_tokens（热路径避免重复切查询）。"""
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


def _split_tokens(raw: str) -> list[str]:
    """还原按行拼接的词表（空串 → 空列表）。"""
    return [tok for tok in (raw or "").split("\n") if tok]


def _load_semantic_profiles(
    conn, wanted_paths: set[str] | None = None
) -> dict[str, SemanticProfile]:
    """读索引库里的条目语义画像；旧索引无画像表/单行损坏时按缺失处理（查询降级现算）。

    ``wanted_paths`` 非空时只解码这些路径（排除归档/未验证等不参与语义冲突的条目）。
    """
    try:
        rows = conn.execute(
            "SELECT path, title_tokens, keywords, keys, neg, aff FROM semantic_profiles"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    profiles: dict[str, SemanticProfile] = {}
    for path, title_tokens, keywords, keys, neg, aff in rows:
        if wanted_paths is not None and path not in wanted_paths:
            continue
        try:
            profiles[path] = semantic_profile_from_dict(
                {
                    "title_tokens": _split_tokens(title_tokens),
                    "keywords": _split_tokens(keywords),
                    "keys": _split_tokens(keys),
                    "neg": json.loads(neg),
                    "aff": json.loads(aff),
                }
            )
        except (ValueError, TypeError):
            continue
    return profiles


def _joined_chunk_text(conn, path: str) -> str:
    """按 ordinal 拼接某路径的全部 chunk 正文（与建索引时画像口径一致）。"""
    rows = conn.execute(
        "SELECT text FROM chunks WHERE path = ? ORDER BY ordinal", (path,)
    ).fetchall()
    return "\n".join(r[0] for r in rows)


def _mark_conflicts(conn, items: list[dict], query: str, today: date) -> int:
    """冲突对标注 + 对立面补入。

    单值冲突（端口/版本/日期/价格/主机）沿用 dream 自动口径，语义型冲突候选由
    dream.detect_semantic_conflicts 提供；两者并存，单值优先，同一条目只标一组。
    语义画像从索引库 semantic_profiles 表直接读（不扫条目正文比对）；旧索引画像
    缺失时对该篇降级现算，不报错。
    命中冲突一方而另一方不在 top-k 时，把另一方以补入条目追加到结果末尾：
    conflict_supplement=true、不占 top-k 名额、score 记 0（调用方能看到对立面）；
    双方都在 top-k 时只标注不补入。返回补入条目数。
    """
    ranked_paths = {it["path"] for it in items if not it.get("conflict_supplement")}
    if not ranked_paths:
        return 0
    # 只取元数据（不读正文）；正文仅单值冲突的 L0/L1 条目与画像降级现算时按需读取
    meta_rows = conn.execute(
        "SELECT path, title_chain, layer, verified FROM chunks ORDER BY path, ordinal"
    ).fetchall()
    grouped: dict[str, dict] = {}
    for path, title_chain, layer, verified in meta_rows:
        if path in grouped:
            continue
        try:
            titles = json.loads(title_chain)
        except (ValueError, TypeError):
            titles = []
        grouped[path] = {"titles": titles, "layer": layer, "verified": verified}

    profiles_map: dict[str, SemanticProfile] = {}
    entries: list[MemoryEntry] = []
    for path in sorted(grouped):
        g = grouped[path]
        try:
            layer = Layer(g["layer"])
            verified = date.fromisoformat(g["verified"]) if g["verified"] else None
        except (ValueError, TypeError):
            continue
        entries.append(
            MemoryEntry(
                id=path,
                layer=layer,
                path=path,
                title=g["titles"][0] if g["titles"] else path,
                tags=[],
                verified=verified,
                content="",
            )
        )

    # 旧索引缺画像（或画像行损坏）：仅对参与语义冲突的条目按需读正文现算，不报错
    semantic_paths = {e.path for e in entries if semantic_candidate(e)}
    profiles_map = _load_semantic_profiles(conn, semantic_paths)
    for entry in entries:
        if entry.path not in semantic_paths or entry.path in profiles_map:
            continue
        entry.content = _joined_chunk_text(conn, entry.path)
        profiles_map[entry.path] = build_semantic_profile(entry)

    # 单值冲突只比 L0/L1：仅这些条目加载正文
    single_entries: list[MemoryEntry] = []
    for entry in entries:
        if entry.layer not in (Layer.L0, Layer.L1):
            continue
        if not entry.content:
            entry.content = _joined_chunk_text(conn, entry.path)
        single_entries.append(entry)

    candidates: list[tuple[int, MemoryEntry, MemoryEntry, str]] = []
    seen_pairs: set[frozenset[str]] = set()
    for a, b, kind in detect_conflicts(single_entries):
        pair_key = frozenset((a.id, b.id))
        if pair_key in seen_pairs:
            continue
        old, new = pick_old_new(a, b)
        seen_pairs.add(pair_key)
        candidates.append((0, old, new, kind))
    for old, new, kind in detect_semantic_conflicts(
        entries, focus_ids=ranked_paths, profiles=profiles_map
    ):
        pair_key = frozenset((old.id, new.id))
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)
        candidates.append((1, old, new, kind))
    # 单值冲突优先，其次语义冲突（同优先级按路径稳定排序，保证结果可复现）
    candidates.sort(key=lambda t: (t[0], t[1].id, t[2].id))

    query_tokens = content_tokens(query)

    def supplement_item(path: str) -> dict | None:
        """按查询词覆盖挑该路径最相关的 chunk，构造补入条目（不占 top-k 名额）。"""
        rows = conn.execute(
            "SELECT id, title_chain, text, layer, verified, ordinal"
            " FROM chunks WHERE path = ? ORDER BY ordinal",
            (path,),
        ).fetchall()
        best: tuple[tuple[int, int, int], tuple] | None = None
        for row in rows:
            cid, _tc, text, _layer, _verified, ordinal = row
            overlap = sum(1 for tok in query_tokens if tok in str(text).lower())
            key = (-overlap, ordinal, int(cid))
            if best is None or key < best[0]:
                best = (key, row)
        if best is None:
            return None
        cid, title_chain, text, layer, verified, ordinal = best[1]
        try:
            verified_date = date.fromisoformat(verified) if verified else None
        except ValueError:
            verified_date = None
        fresh = freshness_of(verified_date, today)
        factor = FRESHNESS_FACTORS[fresh.value]
        return {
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
            "vector_rank": None,
            "keyword_rank": None,
            "vector_distance": None,
            "rrf_score": 0.0,
            "score": 0.0,
            "conflict_group": None,
            "preferred": None,
            "conflict_with": None,
            "conflict_kind": None,
            "conflict_supplement": True,
        }

    annotated: set[str] = set()
    added = 0
    for _priority, old, new, kind in candidates:
        if old.id not in ranked_paths and new.id not in ranked_paths:
            continue
        if old.id in annotated or new.id in annotated:
            continue
        for side in (old, new):
            if side.id in ranked_paths:
                continue
            if any(it["path"] == side.id for it in items):
                continue
            sup = supplement_item(side.id)
            if sup is not None:
                items.append(sup)
                added += 1
        group = f"{kind}:{old.id}->{new.id}"
        for it in items:
            if it["path"] == old.id:
                it["conflict_group"] = group
                it["preferred"] = False
                it["conflict_with"] = new.id
                it["conflict_kind"] = kind
            elif it["path"] == new.id:
                it["conflict_group"] = group
                it["preferred"] = True
                it["conflict_with"] = old.id
                it["conflict_kind"] = kind
        annotated.add(old.id)
        annotated.add(new.id)
    return added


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
                "conflict_supplement_count": 0,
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
        query_tokens = content_tokens(query)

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
            chain = json.loads(title_chain)
            title_cov = coverage_ratio_tokens(query_tokens, " ".join(chain))[0] if chain else 0.0
            score = rrf * factor * (1.0 + TITLE_BOOST_WEIGHT * title_cov)
            item = {
                "chunk_id": cid,
                "path": path,
                "ordinal": ordinal,
                "title_chain": chain,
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
                "conflict_kind": None,
                "conflict_supplement": False,
            }
            scored.append((score, rrf, cid, item))

        # 融合分降序；同分按原始 RRF 降序，再按 chunk_id 稳定排序
        scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
        items = [t[3] for t in scored[:k]]

        _mark_conflicts(conn, items, query, today)
        supplement_count = sum(1 for it in items if it.get("conflict_supplement"))

        # M7 段1 查询覆盖率：top-k 正文覆盖率（返回证据覆盖面）与全库正文覆盖率（库内是否存在）；
        # 冲突补入条目不算排名证据，不参与覆盖率口径
        top_text = "\n".join(
            str(rows_by_id[it["chunk_id"]][3])
            for it in items
            if not it.get("conflict_supplement")
        )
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
        "conflict_supplement_count": supplement_count,
        "low_confidence": low,
        "low_confidence_reason": reason,
        "query_coverage": query_coverage,
        "library_coverage": library_coverage,
        "uncovered_chars": uncovered_chars,
        "low_confidence_thresholds": thresholds(),
    }
