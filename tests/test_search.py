"""M6 段2 接口测试：/index/rebuild 增量 + /search 三模式 + 融合/保鲜/冲突/降级。"""

import hashlib
import json
import math
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import embedding
from backend.app import app
from backend.chunker import chunk_entry, file_hash
from backend.indexer import connect, read_meta, rebuild_index
from backend.search import (
    COVERAGE_MIN,
    FRESHNESS_FACTORS,
    TITLE_BOOST_WEIGHT,
    LOW_CONFIDENCE_HYBRID_MIN_SCORE,
    LOW_CONFIDENCE_KEYWORD_MIN_SCORE,
    LOW_CONFIDENCE_VECTOR_MAX_DISTANCE,
    RRF_K,
    content_tokens,
    coverage_ratio,
    search_index,
    thresholds,
)
from backend.tokenize import tokenize
from backend.parser import parse_entry

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
TODAY = date(2026, 12, 31)
client = TestClient(app)


class HashEmbedder:
    """确定性 512 维词袋假 embedding：共享 token 越多余弦越近；记录每次 embed 的文本。"""

    model_name = "fake/hash-bge-512"
    dim = 512

    def __init__(self, model_name: str | None = None, dim: int | None = None) -> None:
        if model_name:
            self.model_name = model_name
        if dim:
            self.dim = dim
        self.calls: list[list[str]] = []

    def embed(self, texts):
        items = list(texts)
        self.calls.append(items)
        out = []
        for text in items:
            vec = [0.0] * self.dim
            for tok in tokenize(text):
                idx = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:8], 16) % self.dim
                vec[idx] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


def _copy_vault(tmp_path: Path) -> Path:
    target = tmp_path / "vault"
    shutil.copytree(SAMPLE_VAULT, target)
    return target


@pytest.fixture
def built_sample(tmp_path):
    db = tmp_path / "index.sqlite"
    emb = HashEmbedder()
    rebuild_index(SAMPLE_VAULT, db_path=db, embedder=emb, today=TODAY)
    return db, emb


# ---------- rebuild：返回字段 + 增量 ----------


def test_rebuild_full_returns_fields(tmp_path: Path):
    vault = _copy_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    res = rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    data = res.as_dict()
    for key in (
        "chunk_count",
        "file_count",
        "rebuilt_chunks",
        "rebuilt_files",
        "skipped_files",
        "removed_files",
        "elapsed_s",
        "elapsed_ms",
        "index_bytes",
        "embedding_model",
        "embedding_dim",
        "full_rebuild",
        "changed_paths",
        "removed_paths",
    ):
        assert key in data, key
    assert data["full_rebuild"] is True
    assert data["file_count"] == 14
    assert data["chunk_count"] == data["rebuilt_chunks"] > 0
    assert data["skipped_files"] == 0
    assert data["embedding_model"] == "fake/hash-bge-512"
    assert data["embedding_dim"] == 512
    assert data["elapsed_s"] >= 0
    assert data["index_bytes"] == db.stat().st_size > 0
    assert "db_path" not in data  # 不向接口暴露本机路径


def test_rebuild_incremental_skips_unchanged(tmp_path: Path):
    vault = _copy_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    first = rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    emb = HashEmbedder()
    res = rebuild_index(vault, db_path=db, embedder=emb, today=TODAY)
    data = res.as_dict()
    assert data["full_rebuild"] is False
    assert data["rebuilt_chunks"] == 0
    assert data["rebuilt_files"] == 0
    assert data["skipped_files"] == 14
    assert data["chunk_count"] == first.chunk_count
    assert emb.calls == []  # 一篇没变，完全不重算向量


def test_rebuild_incremental_only_recomputes_changed_file(tmp_path: Path):
    vault = _copy_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    first = rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    conn = connect(db)
    try:
        kernel_ids_before = [
            r[0] for r in conn.execute("SELECT id FROM chunks WHERE path = 'kernel/KERNEL.md'").fetchall()
        ]
    finally:
        conn.close()

    target = vault / "memory/facts/local-model-port.md"
    target.write_text(
        target.read_text(encoding="utf-8") + "\n补充：端口变更记录见 changelog。\n",
        encoding="utf-8",
    )

    emb = HashEmbedder()
    res = rebuild_index(vault, db_path=db, embedder=emb, today=TODAY)
    data = res.as_dict()
    assert data["full_rebuild"] is False
    assert data["changed_paths"] == ["memory/facts/local-model-port.md"]
    assert data["rebuilt_files"] == 1
    assert data["skipped_files"] == 13
    assert data["removed_files"] == 0
    # 只嵌入了一篇的 chunk，且确实是那一篇
    assert len(emb.calls) == 1
    embedded_texts = emb.calls[0]
    assert data["rebuilt_chunks"] == len(embedded_texts) >= 1
    assert any("端口变更记录" in t for t in embedded_texts)
    assert all("显卡升级计划" not in t and "蓝绿" not in t for t in embedded_texts)
    # 其他篇的 chunk id 原样保留，未重建
    conn = connect(db)
    try:
        kernel_ids_after = [
            r[0] for r in conn.execute("SELECT id FROM chunks WHERE path = 'kernel/KERNEL.md'").fetchall()
        ]
        port_texts = [
            r[0]
            for r in conn.execute(
                "SELECT text FROM chunks WHERE path = 'memory/facts/local-model-port.md'"
            ).fetchall()
        ]
        stored_hash = conn.execute(
            "SELECT file_hash FROM files WHERE path = 'memory/facts/local-model-port.md'"
        ).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        fts_count = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        vec_count = conn.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
    finally:
        conn.close()
    assert kernel_ids_after == kernel_ids_before
    assert any("端口变更记录" in t for t in port_texts)
    assert stored_hash == file_hash(target)
    assert total == fts_count == vec_count
    assert total >= first.chunk_count


def test_rebuild_removes_deleted_file(tmp_path: Path):
    vault = _copy_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    gone = vault / "memory/facts/gpu-plan.md"
    gone.unlink()
    emb = HashEmbedder()
    res = rebuild_index(vault, db_path=db, embedder=emb, today=TODAY)
    data = res.as_dict()
    assert data["removed_files"] == 1
    assert data["removed_paths"] == ["memory/facts/gpu-plan.md"]
    assert data["rebuilt_chunks"] == 0
    assert emb.calls == []
    conn = connect(db)
    try:
        left = conn.execute(
            "SELECT COUNT(*) FROM chunks WHERE path = 'memory/facts/gpu-plan.md'"
        ).fetchone()[0]
        files_left = conn.execute(
            "SELECT COUNT(*) FROM files WHERE path = 'memory/facts/gpu-plan.md'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert left == 0 and files_left == 0


def test_rebuild_model_change_forces_full_rebuild(tmp_path: Path):
    vault = _copy_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    emb = HashEmbedder(model_name="fake/other-bge-512")
    res = rebuild_index(vault, db_path=db, embedder=emb, today=TODAY)
    data = res.as_dict()
    assert data["full_rebuild"] is True
    assert data["skipped_files"] == 0
    assert data["embedding_model"] == "fake/other-bge-512"
    assert read_meta(db)["embedding_model"] == "fake/other-bge-512"


# ---------- search：三模式 ----------


def test_search_three_modes(built_sample):
    db, emb = built_sample
    kw = search_index(db, "端口", k=5, mode="keyword", today=TODAY)
    vec = search_index(db, "端口", k=5, mode="vector", embedder=emb, today=TODAY)
    hyb = search_index(db, "端口", k=5, mode="hybrid", embedder=emb, today=TODAY)
    fields = (
        "path",
        "title_chain",
        "snippet",
        "layer",
        "verified",
        "verified_missing",
        "freshness",
        "freshness_factor",
        "vector_rank",
        "keyword_rank",
        "vector_distance",
        "rrf_score",
        "score",
        "conflict_group",
        "preferred",
        "conflict_with",
        "conflict_kind",
        "conflict_supplement",
    )
    for res in (kw, vec, hyb):
        assert res["count"] == len(res["results"]) > 0
        assert isinstance(res["low_confidence"], bool)
        for field in fields:
            assert field in res["results"][0], field
    assert all(it["keyword_rank"] is not None and it["vector_rank"] is None for it in kw["results"])
    assert all(it["vector_rank"] is not None and it["keyword_rank"] is None for it in vec["results"])
    top = hyb["results"][0]
    assert top["vector_rank"] is not None and top["keyword_rank"] is not None
    expected_rrf = sum(1 / (RRF_K + rank) for rank in (top["vector_rank"], top["keyword_rank"]))
    assert top["rrf_score"] == pytest.approx(expected_rrf, abs=1e-6)
    title_cov = coverage_ratio("端口", " ".join(top["title_chain"]))[0]
    assert top["score"] == pytest.approx(
        top["rrf_score"] * top["freshness_factor"] * (1 + TITLE_BOOST_WEIGHT * title_cov),
        abs=1e-5,
    )


@pytest.mark.parametrize("mode", ["keyword", "hybrid", "vector"])
def test_two_char_chinese_query_hits_port_entry(built_sample, mode: str):
    db, emb = built_sample
    res = search_index(db, "端口", k=5, mode=mode, embedder=emb, today=TODAY)
    paths = [it["path"] for it in res["results"]]
    assert "memory/facts/local-model-port.md" in paths
    hit = next(it for it in res["results"] if it["path"] == "memory/facts/local-model-port.md")
    assert "8080" in hit["snippet"]
    assert hit["layer"] == "L1"
    assert hit["title_chain"] == ["本地模型服务端口"]


def test_conflict_pair_double_hit_preferred_is_8080(built_sample):
    db, emb = built_sample
    res = search_index(db, "本地模型服务端口", k=10, mode="hybrid", embedder=emb, today=TODAY)
    paths = [it["path"] for it in res["results"]]
    assert "kernel/KERNEL.md" in paths
    assert "memory/facts/local-model-port.md" in paths
    kernel = next(it for it in res["results"] if it["path"] == "kernel/KERNEL.md")
    port = next(it for it in res["results"] if it["path"] == "memory/facts/local-model-port.md")
    # 不删任何一条：冲突双方都在结果里
    assert len([p for p in paths if p in ("kernel/KERNEL.md", "memory/facts/local-model-port.md")]) >= 2
    assert port["conflict_group"] is not None
    assert port["conflict_group"] == kernel["conflict_group"]
    assert port["preferred"] is True  # verified 较新（2026-12-25）的 8080 条目
    assert kernel["preferred"] is False
    assert port["conflict_with"] == "kernel/KERNEL.md"
    assert kernel["conflict_with"] == "memory/facts/local-model-port.md"
    assert "8080" in port["snippet"]


def test_conflict_not_marked_when_only_one_side_in_topk(built_sample):
    db, emb = built_sample
    res = search_index(db, "显卡升级计划", k=1, mode="keyword", today=TODAY)
    assert res["results"][0]["path"] == "memory/facts/gpu-plan.md"
    assert res["results"][0]["conflict_group"] is None


def test_semantic_conflict_supplement_marks_partner_without_occupying_topk(built_sample):
    """命中语义冲突一方时补入另一方：补入条目标 conflict_supplement，不占 top-k 名额。"""
    db, _emb = built_sample
    res = search_index(db, "部署脚本现在用什么方案？", k=1, mode="keyword", today=TODAY)
    assert res["conflict_supplement_count"] == 1
    ranked = [it for it in res["results"] if not it["conflict_supplement"]]
    supp = [it for it in res["results"] if it["conflict_supplement"]]
    assert len(ranked) == 1 and len(supp) == 1
    assert ranked[0]["path"] == "memory/facts/deploy-strategy-new.md"
    assert supp[0]["path"] == "memory/facts/deploy-strategy-old.md"
    new, old = ranked[0], supp[0]
    assert new["conflict_kind"] == "semantic"
    assert old["conflict_kind"] == "semantic"
    assert new["conflict_group"] == old["conflict_group"]
    assert new["preferred"] is True and old["preferred"] is False
    assert new["conflict_with"] == old["path"]
    assert old["conflict_with"] == new["path"]
    assert supp[0]["score"] == 0.0


def test_semantic_conflict_detection_false_positive_controls():
    """语义冲突误报控制：无对立、无跨条目指代、归属/层级排除、等 verified 的 preferred 规则。"""
    from backend.dream import detect_semantic_conflicts
    from backend.parser import Layer, MemoryEntry

    def entry(path, content, verified, layer=Layer.L1):
        return MemoryEntry(
            id=path,
            layer=layer,
            path=path,
            title=path.rsplit("/", 1)[-1],
            tags=[],
            verified=verified,
            content=content,
        )

    # 双方都正向（无停用表述）→ 不算冲突
    a = entry("facts/alpha.md", "# 部署策略\n\nalpha 部署脚本当前使用 `widget-x` 方案。", date(2026, 11, 2))
    b = entry("facts/beta.md", "# 部署策略\n\nbeta 部署脚本也使用 `widget-x` 方案。", date(2026, 12, 26))
    assert detect_semantic_conflicts([a, b]) == []

    # 有对立但对立从句未提及对方标题主题词 → 不标注（误报控制）
    c = entry("facts/alpha.md", "# 部署脚本说明\n\nalpha 模块当前使用 `widget-x` 方案部署脚本。", date(2026, 11, 2))
    d = entry("facts/beta.md", "# 部署脚本说明\n\nbeta 模块已停用 `widget-x` 方案部署脚本。", date(2026, 12, 26))
    assert detect_semantic_conflicts([c, d]) == []

    # 归档层不参与语义冲突
    e = entry("archive/alpha.md", "# 部署策略\n\nalpha 部署脚本使用 `widget-x` 方案。", date(2026, 11, 2), Layer.L3)
    assert detect_semantic_conflicts([e, b]) == []

    # verified 相同时：宣告停用（负向）的一方为 preferred
    f = entry("facts/alpha.md", "# alpha 部署策略\n\nalpha 部署脚本当前使用 `widget-x` 方案。", date(2026, 12, 13))
    g = entry(
        "facts/beta.md",
        "# beta 部署策略\n\nbeta 部署说明：`widget-x` 已停用，alpha 部署策略现改用 `widget-y`。",
        date(2026, 12, 13),
    )
    pairs = detect_semantic_conflicts([f, g])
    assert len(pairs) == 1
    old, new, kind = pairs[0]
    assert kind == "semantic"
    assert old.id == "facts/alpha.md" and new.id == "facts/beta.md"


def _make_freshness_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    body = "部署脚本统一使用蓝绿切换方案。\n"
    dates = {
        "a-stale.md": (TODAY - timedelta(days=120)).isoformat(),
        "b-aging.md": (TODAY - timedelta(days=60)).isoformat(),
        "c-fresh.md": (TODAY - timedelta(days=5)).isoformat(),
    }
    for name, verified in dates.items():
        (vault / name).write_text(
            f"---\ntags: [fact]\nverified: {verified}\n---\n\n# 部署备忘\n\n{body}",
            encoding="utf-8",
        )
    return vault


def test_stale_freshness_downranks(tmp_path: Path):
    vault = _make_freshness_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    res = search_index(db, "蓝绿切换方案", k=5, mode="keyword", today=TODAY)
    paths = [it["path"] for it in res["results"]]
    # 原始 BM25 同分按 rowid 排序为 stale→aging→fresh；保鲜降权后反转为 fresh→aging→stale
    stale = next(it for it in res["results"] if it["path"] == "a-stale.md")
    aging = next(it for it in res["results"] if it["path"] == "b-aging.md")
    fresh = next(it for it in res["results"] if it["path"] == "c-fresh.md")
    assert stale["keyword_rank"] == 1 and aging["keyword_rank"] == 2 and fresh["keyword_rank"] == 3
    assert paths == ["c-fresh.md", "b-aging.md", "a-stale.md"]
    assert (stale["freshness"], stale["freshness_factor"]) == ("stale", 0.85)
    assert (aging["freshness"], aging["freshness_factor"]) == ("aging", 0.9)
    assert (fresh["freshness"], fresh["freshness_factor"]) == ("fresh", 1.0)
    assert fresh["score"] > aging["score"] > stale["score"]
    assert FRESHNESS_FACTORS == {"fresh": 1.0, "aging": 0.9, "stale": 0.85, "missing": 1.0}


def test_missing_verified_marked_with_neutral_factor(built_sample):
    db, emb = built_sample
    res = search_index(db, "Embedding 选型", k=5, mode="keyword", today=TODAY)
    hit = next(it for it in res["results"] if it["path"] == "memory/facts/embedding-choice.md")
    assert hit["verified"] is None
    assert hit["verified_missing"] is True
    assert hit["freshness"] == "missing"
    assert hit["freshness_factor"] == 1.0


def test_no_evidence_query_low_confidence(built_sample):
    db, emb = built_sample
    res = search_index(db, "明天苏州天气如何", k=5, mode="hybrid", embedder=emb, today=TODAY)
    assert res["low_confidence"] is True
    assert res["low_confidence_reason"] in (
        "no_hits",
        "top1_below_threshold",
        "coverage_below_threshold",
    )
    note = res["low_confidence_thresholds"]["note"]
    assert "校准" in note and "eval-log" in note
    assert res["low_confidence_thresholds"] == thresholds()


def test_supported_query_not_low_confidence(built_sample):
    db, emb = built_sample
    res = search_index(db, "端口", k=5, mode="hybrid", embedder=emb, today=TODAY)
    assert res["low_confidence"] is False
    assert res["low_confidence_reason"] is None


def test_low_confidence_score_thresholds_calibrated_for_rrf_k30():
    # 2027-01-01 用公开集 + 私有集分布复核：hybrid 0.048 / keyword 0.027，
    # vector 距离阈值维持 0.558（分布依据见 docs/eval-log.md）
    assert RRF_K == 30
    assert LOW_CONFIDENCE_HYBRID_MIN_SCORE == 0.048
    assert LOW_CONFIDENCE_KEYWORD_MIN_SCORE == 0.027
    assert LOW_CONFIDENCE_VECTOR_MAX_DISTANCE == 0.558
    t = thresholds()
    assert t["hybrid_min_score"] == 0.048
    assert t["keyword_min_score"] == 0.027
    assert t["vector_max_distance"] == 0.558


# ---------- M7 段1：查询覆盖率第二道判定 ----------


def test_content_tokens_drops_stopword_bigrams():
    # 虚词/疑问词 bigram（满的/的银/号是/是多/多少）被丢弃，只留内容 bigram
    assert content_tokens("林小满的银行卡号是多少？") == ["林小", "小满", "银行", "行卡", "卡号"]
    assert content_tokens("是什么？") == []
    # 字母数字串保留
    assert content_tokens("本地端口 8080 是多少") == ["本地", "地端", "端口", "8080"]


def test_coverage_ratio_entity_hit_attribute_missing_is_low():
    # 实体「林小满」命中，但属性「银行卡号」不在正文 → 覆盖率明显低于阈值
    cov, uncovered = coverage_ratio("林小满的银行卡号是多少", "林小满详细画像 设备：14 寸轻薄本")
    assert cov == 0.4286
    assert uncovered == ["银", "行", "卡", "号"]
    assert cov < COVERAGE_MIN


def test_coverage_ratio_supported_query_is_high():
    cov, uncovered = coverage_ratio("林小满的详细画像里写了什么", "林小满详细画像 设备 14 寸轻薄本")
    assert cov >= COVERAGE_MIN
    assert uncovered == ["里", "写"]
    # 查询没有内容 token 时不触发拒答
    assert coverage_ratio("是什么？", "任意正文") == (1.0, [])


def test_entity_hit_attribute_missing_low_confidence_all_modes(built_sample):
    db, emb = built_sample
    for mode in ("keyword", "hybrid", "vector"):
        res = search_index(
            db, "林小满的银行卡号是多少", k=5, mode=mode, embedder=None if mode == "keyword" else emb, today=TODAY
        )
        # 实体命中：仍有召回结果；但属性不在库内 → 判拒答
        assert res["count"] > 0
        assert res["low_confidence"] is True
        assert res["library_coverage"] < COVERAGE_MIN
        assert res["query_coverage"] <= res["library_coverage"]
        if mode in ("keyword", "hybrid"):
            assert res["low_confidence_reason"] == "coverage_below_threshold"
            assert "银" in res["uncovered_chars"]


@pytest.mark.parametrize("query", ["林小满的生日是哪天", "林小满的手机号是多少"])
def test_attribute_absent_queries_refused_by_coverage(built_sample, query: str):
    db, emb = built_sample
    for mode in ("keyword", "hybrid", "vector"):
        res = search_index(db, query, k=5, mode=mode, embedder=None if mode == "keyword" else emb, today=TODAY)
        assert res["low_confidence"] is True
        assert res["library_coverage"] < COVERAGE_MIN


@pytest.mark.parametrize("query", ["本地模型服务端口是多少", "林小满的详细画像里写了什么"])
def test_supported_queries_not_falsely_rejected_by_coverage(built_sample, query: str):
    db, emb = built_sample
    for mode in ("keyword", "hybrid"):
        res = search_index(db, query, k=5, mode=mode, embedder=None if mode == "keyword" else emb, today=TODAY)
        assert res["low_confidence"] is False
        assert res["low_confidence_reason"] is None
        assert res["query_coverage"] >= COVERAGE_MIN
        assert res["library_coverage"] >= COVERAGE_MIN


def test_search_reports_coverage_fields_and_threshold(built_sample):
    db, emb = built_sample
    res = search_index(db, "端口", k=5, mode="hybrid", embedder=emb, today=TODAY)
    assert "query_coverage" in res and "library_coverage" in res
    assert res["low_confidence_thresholds"]["coverage_min"] == COVERAGE_MIN
    assert thresholds()["coverage_min"] == COVERAGE_MIN
    # no_hits 分支同样回显覆盖率字段
    empty = search_index(db, "明天苏州天气如何", k=5, mode="keyword", today=TODAY)
    assert empty["low_confidence_reason"] == "no_hits"
    assert empty["query_coverage"] == 0.0
    assert empty["library_coverage"] < COVERAGE_MIN


# ---------- API：/index/rebuild 与 /search ----------


# ---------- 语义画像预计算进索引 ----------


def _read_profile(db: Path, path: str) -> dict | None:
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT layer, verified, title, title_tokens, keywords, keys, neg, aff,"
            " profile_version FROM semantic_profiles WHERE path = ?",
            (path,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    layer, verified, title, title_tokens, keywords, keys, neg, aff, version = row
    return {
        "layer": layer,
        "verified": verified,
        "title": title,
        "title_tokens": set(title_tokens.split("\n")) if title_tokens else set(),
        "keywords": set(keywords.split("\n")) if keywords else set(),
        "keys": set(keys.split("\n")) if keys else set(),
        "neg": json.loads(neg),
        "aff": json.loads(aff),
        "profile_version": version,
    }


def test_build_index_persists_semantic_profiles(built_sample):
    db, _emb = built_sample
    assert read_meta(db)["semantic_profile_version"] == "1"

    new_prof = _read_profile(db, "memory/facts/deploy-strategy-new.md")
    old_prof = _read_profile(db, "memory/facts/deploy-strategy-old.md")
    assert new_prof is not None and old_prof is not None
    # 主题词（_keywords 口径）+ 标题主题词 + 具名键 + 正负从句均已落库
    assert "脚本" in new_prof["keywords"] and "部署" in new_prof["keywords"]
    assert {"部署", "策略"} <= new_prof["title_tokens"]
    assert "rolling-restart" in new_prof["keys"] and "blue-green" in new_prof["keys"]
    assert "rolling-restart" in new_prof["neg"]
    assert "rolling-restart" in old_prof["aff"]
    assert new_prof["layer"] == "L1" and new_prof["verified"] == "2026-12-26"
    assert new_prof["profile_version"] == "1"

    conn = connect(db)
    try:
        total = conn.execute("SELECT COUNT(*) FROM semantic_profiles").fetchone()[0]
    finally:
        conn.close()
    assert total == 14


def test_rebuild_incremental_updates_and_removes_semantic_profile(tmp_path: Path):
    vault = _copy_vault(tmp_path)
    db = tmp_path / "index.sqlite"
    rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    target = vault / "memory/facts/deploy-strategy-new.md"
    untouched_before = _read_profile(db, "memory/facts/deploy-strategy-old.md")

    target.write_text(
        "---\ntags: [fact, deploy]\nverified: 2026-12-28\n---\n\n"
        "# 部署策略\n\n部署脚本当前使用 `canary` 方案，`blue-green` 已停用。\n",
        encoding="utf-8",
    )
    emb = HashEmbedder()
    res = rebuild_index(vault, db_path=db, embedder=emb, today=TODAY)
    assert res.changed_paths == ["memory/facts/deploy-strategy-new.md"]
    assert len(emb.calls) == 1
    updated = _read_profile(db, "memory/facts/deploy-strategy-new.md")
    assert updated is not None
    assert "canary" in updated["keys"] and "blue-green" in updated["neg"]
    assert "canary" not in _read_profile(db, "memory/facts/deploy-strategy-old.md")["keys"]
    assert _read_profile(db, "memory/facts/deploy-strategy-old.md") == untouched_before

    target.unlink()
    res2 = rebuild_index(vault, db_path=db, embedder=HashEmbedder(), today=TODAY)
    assert res2.removed_paths == ["memory/facts/deploy-strategy-new.md"]
    assert _read_profile(db, "memory/facts/deploy-strategy-new.md") is None


def test_old_index_without_profile_table_falls_back_and_backfills(tmp_path: Path):
    """旧索引无画像表：查询降级现算不报错、冲突结果一致；增量重建只补画像不重算向量。"""
    db = tmp_path / "index.sqlite"
    emb = HashEmbedder()
    rebuild_index(SAMPLE_VAULT, db_path=db, embedder=emb, today=TODAY)
    query = "部署脚本现在用什么方案？"
    with_profiles = search_index(db, query, k=1, mode="keyword", today=TODAY)

    conn = connect(db)
    try:
        conn.execute("DROP TABLE semantic_profiles")
        conn.commit()
    finally:
        conn.close()

    # 画像表不存在：不报错，语义冲突仍能靠正文降级现算标注/补入
    fallback = search_index(db, query, k=1, mode="keyword", today=TODAY)
    assert fallback["conflict_supplement_count"] == 1
    assert fallback["results"][0]["conflict_kind"] == "semantic"
    assert [
        (it["path"], it["conflict_group"], it["preferred"]) for it in fallback["results"]
    ] == [(it["path"], it["conflict_group"], it["preferred"]) for it in with_profiles["results"]]

    # 增量重建：文件 hash 全命中不重算向量，但自动补建缺失画像
    emb2 = HashEmbedder()
    res = rebuild_index(SAMPLE_VAULT, db_path=db, embedder=emb2, today=TODAY)
    assert emb2.calls == []
    assert res.rebuilt_chunks == 0 and res.rebuilt_files == 0
    conn = connect(db)
    try:
        total = conn.execute("SELECT COUNT(*) FROM semantic_profiles").fetchone()[0]
    finally:
        conn.close()
    assert total == 14
    assert _read_profile(db, "memory/facts/deploy-strategy-new.md") is not None
    after = search_index(db, query, k=1, mode="keyword", today=TODAY)
    assert after["conflict_supplement_count"] == 1


def test_missing_single_profile_row_falls_back_and_backfills(tmp_path: Path):
    db = tmp_path / "index.sqlite"
    emb = HashEmbedder()
    rebuild_index(SAMPLE_VAULT, db_path=db, embedder=emb, today=TODAY)
    conn = connect(db)
    try:
        conn.execute(
            "DELETE FROM semantic_profiles WHERE path = 'memory/facts/deploy-strategy-old.md'"
        )
        conn.commit()
    finally:
        conn.close()

    res = search_index(db, "部署脚本现在用什么方案？", k=1, mode="keyword", today=TODAY)
    assert res["conflict_supplement_count"] == 1
    assert res["results"][0]["conflict_kind"] == "semantic"

    emb2 = HashEmbedder()
    rebuilt = rebuild_index(SAMPLE_VAULT, db_path=db, embedder=emb2, today=TODAY)
    assert rebuilt.rebuilt_chunks == 0 and emb2.calls == []
    assert _read_profile(db, "memory/facts/deploy-strategy-old.md") is not None


def test_api_search_without_index_returns_400(monkeypatch):
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    r = client.get("/search", params={"q": "端口", "mode": "keyword"})
    assert r.status_code == 400
    assert "索引尚未建立" in r.json()["detail"]


def test_api_rebuild_and_search(monkeypatch):
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    r = client.post("/index/rebuild")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["file_count"] == 14
    assert body["chunk_count"] > 0
    assert body["embedding_model"] == "fake/hash-bge-512"
    assert body["embedding_dim"] == 512
    assert "elapsed_s" in body and "skipped_files" in body

    # 第二次 rebuild：全部跳过，不重算向量
    emb2 = HashEmbedder()
    monkeypatch.setattr(embedding, "make_embedder", lambda: emb2)
    r2 = client.post("/index/rebuild")
    assert r2.status_code == 200
    assert r2.json()["rebuilt_chunks"] == 0
    assert r2.json()["skipped_files"] == 14
    assert emb2.calls == []

    for mode in ("hybrid", "vector", "keyword"):
        s = client.get("/search", params={"q": "端口", "k": 5, "mode": mode})
        assert s.status_code == 200, s.text
        data = s.json()
        assert data["mode"] == mode
        assert data["count"] > 0
        assert any(it["path"] == "memory/facts/local-model-port.md" for it in data["results"])

    bad_mode = client.get("/search", params={"q": "端口", "mode": "bad"})
    assert bad_mode.status_code == 422
    blank = client.get("/search", params={"q": "   ", "mode": "keyword"})
    assert blank.status_code == 400


def test_new_m6_endpoints_require_token_when_set(monkeypatch):
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())
    monkeypatch.setenv("MEMLAYERS_TOKEN", "test-fake-token-not-a-real-secret")
    headers = {"Authorization": "Bearer test-fake-token-not-a-real-secret"}
    assert client.get("/search", params={"q": "端口", "mode": "keyword"}).status_code == 401
    assert client.post("/index/rebuild").status_code == 401
    assert client.post("/index/rebuild", headers=headers).status_code == 200
    ok = client.get("/search", params={"q": "端口", "mode": "hybrid"}, headers=headers)
    assert ok.status_code == 200
    assert ok.json()["count"] > 0


def test_title_chain_coverage_boosts_ranking(tmp_path: Path):
    """同文件两节正文完全相同（本节标题行也相同），只有祖先标题链不同：命中查询
    标题链的节应排在前面，验证标题链覆盖加权生效。"""
    body = (
        "# 文档\n\n"
        "## 部署策略\n\n"
        "### 详情\n\n"
        "共同正文提到部署要怎么做。\n\n"
        "## 香蕉记录\n\n"
        "### 详情\n\n"
        "共同正文提到部署要怎么做。\n"
    )
    p = tmp_path / "nested.md"
    p.write_text(body, encoding="utf-8")
    entry = parse_entry(p, tmp_path, today=TODAY)
    chunks = chunk_entry(entry, file_hash(p))
    assert [c.title_chain for c in chunks] == [
        ["文档", "部署策略", "详情"],
        ["文档", "香蕉记录", "详情"],
    ]
    # 两节正文逐字相同，直接比较检索文本（入库 FTS 口径）
    from backend.tokenize import fts_text
    assert fts_text(chunks[0].text) == fts_text(chunks[1].text)
    db = tmp_path / "index.sqlite"
    rebuild_index(tmp_path, db_path=db, embedder=HashEmbedder(), today=TODAY)
    res = search_index(db, "部署策略", k=2, mode="keyword", today=TODAY)
    assert len(res["results"]) == 2
    assert res["results"][0]["title_chain"] == ["文档", "部署策略", "详情"]
    assert res["results"][0]["score"] > res["results"][1]["score"]
