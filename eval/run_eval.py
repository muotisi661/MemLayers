"""M6 评估集跑分脚本：固定配置三模式各跑一行指标。

口径：
- 固定配置：k=5、RRF k=60、保鲜降权 fresh 1.0 / aging 0.9 / stale 0.7 / missing 1.0，基准日写入输出；
- Recall@5：支持题（事实/跨篇/冲突）期望路径在 top-5 的覆盖率，按期望路径数取平均；
- 引用正确率：支持题期望条目（路径 + 标题链）全部命中 top-5 的题占比；
- 无依据拒答率：无依据题 low_confidence=true 的占比（M7 段1 起含查询覆盖率判定）；
- 支持题误拒：支持题 low_confidence=true 的题号（应为空）；
- 覆盖率分布：查询内容字符覆盖率 query_coverage（top-k 正文）/ library_coverage（全库正文），阈值 COVERAGE_MIN；
- 冲突处理正确率：冲突题冲突对双命中且 conflict_group 一致、preferred 指向 verified 较新者的占比；
- p50 延迟：30 题单次 search_index 调用耗时中位数（毫秒，预热 1 次后计时）。

用法：
  python eval/run_eval.py --date 2026-12-31 --json eval/results/m6-baseline.json
  python eval/run_eval.py --calibrate    # 打印无依据题校准用的 top-1 分数/距离分布
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from backend.embedding import FastEmbedder  # noqa: E402
from backend.indexer import rebuild_index  # noqa: E402
from backend.search import COVERAGE_MIN, FRESHNESS_FACTORS, MODES, RRF_K, search_index  # noqa: E402

EVAL_SET_PATH = REPO_ROOT / "eval" / "eval-set.json"
DEFAULT_VAULT = REPO_ROOT / "sample-vault"
K = 5
SUPPORTED_CATEGORIES = ("fact", "cross", "conflict")
CATEGORY_COUNTS = {"fact": 12, "cross": 8, "conflict": 7, "no_evidence": 5}


def load_eval_set(path: Path = EVAL_SET_PATH) -> dict:
    """读取评估集 JSON。"""
    return json.loads(path.read_text(encoding="utf-8"))


def parse_category_counts(text: str) -> dict[str, int]:
    """解析命令行 `fact=8,cross=5,conflict=3,no_evidence=4` 为分布 dict。"""
    out: dict[str, int] = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"类型分布格式应为 cat=n：{part}")
        cat, _, n = part.partition("=")
        out[cat.strip()] = int(n)
    if not out:
        raise ValueError("类型分布为空")
    return out


def validate_eval_set(
    data: dict,
    vault: Path = DEFAULT_VAULT,
    expected_counts: dict[str, int] | None = None,
    expected_total: int | None = None,
) -> list[str]:
    """校验评估集结构与期望路径存在性，返回问题列表（空列表为通过）。

    题量与类型分布可由 `expected_counts` / `expected_total` 覆盖；
    都不传时沿用公开集 v1.1 口径（32 题，12/8/7/5）。
    """
    problems: list[str] = []
    questions = data.get("questions", [])
    counts_expected = dict(CATEGORY_COUNTS if expected_counts is None else expected_counts)
    total_expected = (
        expected_total if expected_total is not None else sum(counts_expected.values())
    )
    if len(questions) != total_expected:
        problems.append(f"题目总数应为 {total_expected}，实际 {len(questions)}")
    counts = Counter(q.get("category") for q in questions)
    for cat, want in counts_expected.items():
        if counts.get(cat, 0) != want:
            problems.append(f"{cat} 应为 {want} 题，实际 {counts.get(cat, 0)}")
    ids = [q.get("id") for q in questions]
    if len(set(ids)) != len(ids):
        problems.append("题目 id 有重复")
    for q in questions:
        qid = q.get("id", "?")
        cat = q.get("category")
        if not str(q.get("question", "")).strip():
            problems.append(f"{qid}: 题面为空")
        expected = q.get("expected", [])
        if cat == "no_evidence":
            if expected:
                problems.append(f"{qid}: 无依据题不应有 expected")
            continue
        want_entries = 1 if cat == "fact" else 2
        if len(expected) < want_entries:
            problems.append(f"{qid}: 期望条目至少 {want_entries} 条，实际 {len(expected)}")
        for entry in expected:
            path = entry.get("path", "")
            if not (vault / path).is_file():
                problems.append(f"{qid}: 期望路径不存在 {path}")
            if not entry.get("title_chain"):
                problems.append(f"{qid}: 期望标题链为空 {path}")
        if cat == "conflict":
            conflict = q.get("conflict") or {}
            paths = {e.get("path") for e in expected}
            old, new, preferred = conflict.get("old"), conflict.get("new"), conflict.get("preferred")
            if old not in paths or new not in paths or preferred != new:
                problems.append(f"{qid}: conflict 标注与 expected 不一致")
    return problems


def _citation_matched(item: dict, expected_entry: dict) -> bool:
    """条目的路径与标题链与期望一致。"""
    return item.get("path") == expected_entry.get("path") and list(
        item.get("title_chain") or []
    ) == list(expected_entry.get("title_chain") or [])


def score_question(question: dict, result: dict) -> dict:
    """对单题结果计算命中情况（纯函数，便于测试）。

    conflict_supplement=true 的冲突补入条目不计入 top-5 召回与引用正确率（不占 top-k 名额），
    但参与冲突处理正确率判定（调用方能看到对立面）。
    """
    all_items = result.get("results", [])
    items = [it for it in all_items if not it.get("conflict_supplement")]
    top_paths = [it.get("path") for it in items]
    expected = question.get("expected", [])
    expected_paths = [e["path"] for e in expected]
    hit_paths = [p for p in expected_paths if p in top_paths]
    recall = len(hit_paths) / len(expected_paths) if expected_paths else None

    citation_correct = None
    if expected:
        citation_correct = all(
            any(_citation_matched(it, e) for it in items) for e in expected
        )

    conflict_correct = None
    conflict = question.get("conflict")
    if conflict:
        old, new, preferred = conflict["old"], conflict["new"], conflict["preferred"]
        old_item = next(
            (it for it in all_items if it.get("path") == old and it.get("conflict_group")),
            None,
        )
        new_item = next(
            (it for it in all_items if it.get("path") == new and it.get("conflict_group")),
            None,
        )
        conflict_correct = bool(
            old_item
            and new_item
            and old_item.get("conflict_group")
            and old_item.get("conflict_group") == new_item.get("conflict_group")
            and old_item.get("preferred") is (old == preferred)
            and new_item.get("preferred") is (new == preferred)
            and new_item.get("conflict_with") == old
            and old_item.get("conflict_with") == new
        )

    return {
        "id": question["id"],
        "category": question["category"],
        "top5_paths": top_paths,
        "expected_paths": expected_paths,
        "hit_paths": hit_paths,
        "recall_at_5": recall,
        "citation_correct": citation_correct,
        "conflict_correct": conflict_correct,
        "low_confidence": bool(result.get("low_confidence")),
        "low_confidence_reason": result.get("low_confidence_reason"),
        "query_coverage": result.get("query_coverage"),
        "library_coverage": result.get("library_coverage"),
        "top1_score": items[0].get("score") if items else None,
        "top1_vector_distance": items[0].get("vector_distance") if items else None,
    }


def summarize(rows: list[dict]) -> dict:
    """把逐题结果聚合成一行指标。"""
    supported = [r for r in rows if r["category"] in SUPPORTED_CATEGORIES]
    no_evidence = [r for r in rows if r["category"] == "no_evidence"]
    conflicts = [r for r in rows if r["category"] == "conflict"]
    recall_values = [r["recall_at_5"] for r in supported if r["recall_at_5"] is not None]
    missed = [
        r["id"] for r in supported if r["recall_at_5"] is None or r["recall_at_5"] < 1.0
    ]
    citation_wrong = [r["id"] for r in supported if not r["citation_correct"]]
    no_evidence_fp = [r["id"] for r in no_evidence if not r["low_confidence"]]
    conflict_wrong = [r["id"] for r in conflicts if not r["conflict_correct"]]
    support_false_reject = [r["id"] for r in supported if r["low_confidence"]]
    return {
        "supported_total": len(supported),
        "recall_at_5": round(sum(recall_values) / len(recall_values), 4) if recall_values else None,
        "full_hit_rate": round(
            len([r for r in supported if r["recall_at_5"] == 1.0]) / len(supported), 4
        )
        if supported
        else None,
        "citation_accuracy": round(
            len([r for r in supported if r["citation_correct"]]) / len(supported), 4
        )
        if supported
        else None,
        "no_evidence_refusal_rate": round(
            len([r for r in no_evidence if r["low_confidence"]]) / len(no_evidence), 4
        )
        if no_evidence
        else None,
        "conflict_accuracy": round(
            len([r for r in conflicts if r["conflict_correct"]]) / len(conflicts), 4
        )
        if conflicts
        else None,
        "missed_ids": missed,
        "citation_wrong_ids": citation_wrong,
        "no_evidence_false_accept_ids": no_evidence_fp,
        "conflict_wrong_ids": conflict_wrong,
        "support_false_reject_ids": support_false_reject,
    }


def calibration_stats(rows: list[dict], mode: str) -> dict:
    """提取校准用分布：支持题 top-1 最低分 vs 无依据题 top-1 最高分；另附覆盖率分布。"""
    supported = [r for r in rows if r["category"] in SUPPORTED_CATEGORIES]
    no_evidence = [r for r in rows if r["category"] == "no_evidence"]

    def cov_val(r):
        return r["library_coverage"] if r["library_coverage"] is not None else 0.0

    coverage = {
        "supported_min": min(cov_val(r) for r in supported),
        "supported_min_ids": [r["id"] for r in supported if cov_val(r) == min(cov_val(x) for x in supported)],
        "no_evidence_max": max(cov_val(r) for r in no_evidence),
        "no_evidence_max_ids": [r["id"] for r in no_evidence if cov_val(r) == max(cov_val(x) for x in no_evidence)],
        "no_evidence_coverages": {r["id"]: r["library_coverage"] for r in no_evidence},
        "supported_coverages": {r["id"]: r["library_coverage"] for r in supported},
        "query_coverages": {r["id"]: r["query_coverage"] for r in rows},
    }
    if mode in ("hybrid", "keyword"):
        def val(r):
            return r["top1_score"] if r["top1_score"] is not None else float("-inf")
        return {
            "supported_min": min(val(r) for r in supported),
            "no_evidence_max": max(val(r) for r in no_evidence),
            "supported_min_ids": [r["id"] for r in supported if val(r) == min(val(x) for x in supported)],
            "no_evidence_max_ids": [r["id"] for r in no_evidence if val(r) == max(val(x) for x in no_evidence)],
            "no_evidence_scores": {r["id"]: r["top1_score"] for r in no_evidence},
            "coverage": coverage,
        }
    def dist(r):
        return (
            r["top1_vector_distance"]
            if r["top1_vector_distance"] is not None
            else float("inf")
        )
    return {
        "supported_max_distance": max(dist(r) for r in supported),
        "no_evidence_min_distance": min(dist(r) for r in no_evidence),
        "supported_max_ids": [r["id"] for r in supported if dist(r) == max(dist(x) for x in supported)],
        "no_evidence_min_ids": [r["id"] for r in no_evidence if dist(r) == min(dist(x) for x in no_evidence)],
        "no_evidence_distances": {r["id"]: r["top1_vector_distance"] for r in no_evidence},
        "coverage": coverage,
    }


def run_eval(
    eval_set: dict,
    vault: Path = DEFAULT_VAULT,
    base_date: date | None = None,
    k: int = K,
    modes: tuple[str, ...] = MODES,
    embedder=None,
) -> dict:
    """建索引并按模式跑全集，返回配置快照 + 三模式指标 + 逐题明细。"""
    base_date = base_date or date.today()
    embedder = embedder or FastEmbedder()
    questions = eval_set["questions"]
    with tempfile.TemporaryDirectory(prefix="memlayers-eval-") as tmp:
        db = Path(tmp) / "index.sqlite"
        build = rebuild_index(vault, db_path=db, embedder=embedder, today=base_date)
        modes_out: dict[str, dict] = {}
        for mode in modes:
            use_embedder = None if mode == "keyword" else embedder
            # 预热：模型已加载后再开始计时
            search_index(db, "预热查询", k=k, mode=mode, embedder=use_embedder, today=base_date)
            rows: list[dict] = []
            latencies_ms: list[float] = []
            for q in questions:
                t0 = time.perf_counter()
                res = search_index(
                    db, q["question"], k=k, mode=mode, embedder=use_embedder, today=base_date
                )
                latencies_ms.append((time.perf_counter() - t0) * 1000)
                rows.append(score_question(q, res))
            summary = summarize(rows)
            summary["p50_latency_ms"] = round(statistics.median(latencies_ms), 2)
            summary["p95_latency_ms"] = round(
                sorted(latencies_ms)[max(int(len(latencies_ms) * 0.95) - 1, 0)], 2
            )
            summary["calibration"] = calibration_stats(rows, mode)
            summary["rows"] = rows
            modes_out[mode] = summary

    return {
        "config": {
            "eval_set": "eval/eval-set.json",
            "eval_set_version": eval_set.get("version"),
            "vault": str(vault.relative_to(REPO_ROOT)).replace("\\", "/")
            if vault.resolve().is_relative_to(REPO_ROOT)
            else vault.name,
            "base_date": base_date.isoformat(),
            "k": k,
            "rrf_k": RRF_K,
            "freshness_factors": FRESHNESS_FACTORS,
            "coverage_min": COVERAGE_MIN,
            "embedding_model": getattr(embedder, "model_name", None),
            "embedding_dim": getattr(embedder, "dim", None),
            "chunk_count": build.chunk_count,
            "file_count": build.file_count,
            "index_build_elapsed_s": round(build.elapsed_s, 3),
            "index_bytes": build.index_bytes,
        },
        "modes": modes_out,
    }


def format_markdown(out: dict) -> str:
    """输出可直接贴进 docs/eval-log.md 的指标表。"""
    lines = [
        "| 模式 | Recall@5 | 全体命中率 | 引用正确率 | 无依据拒答率 | 冲突处理正确率 | p50 延迟(ms) |",
        "|---|---|---|---|---|---|---|",
    ]
    for mode in ("keyword", "hybrid", "vector"):
        m = out["modes"].get(mode)
        if not m:
            continue
        lines.append(
            f"| {mode} | {m['recall_at_5']} | {m['full_hit_rate']} | {m['citation_accuracy']} | "
            f"{m['no_evidence_refusal_rate']} | {m['conflict_accuracy']} | {m['p50_latency_ms']} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="MemLayers M6 评估集跑分")
    parser.add_argument("--eval-set", type=Path, default=EVAL_SET_PATH)
    parser.add_argument("--vault", type=Path, default=DEFAULT_VAULT)
    parser.add_argument("--date", type=str, default=date.today().isoformat())
    parser.add_argument("--k", type=int, default=K)
    parser.add_argument("--modes", type=str, default=",".join(MODES))
    parser.add_argument("--json", type=Path, default=None, help="完整结果 JSON 输出路径")
    parser.add_argument("--calibrate", action="store_true", help="额外打印阈值校准分布")
    parser.add_argument(
        "--expected-counts",
        type=str,
        default=None,
        help="覆盖类型分布校验，如 fact=8,cross=5,conflict=3,no_evidence=4（默认公开集 12/8/5/5）",
    )
    parser.add_argument(
        "--expected-total",
        type=int,
        default=None,
        help="覆盖题目总数校验（默认取类型分布之和，即公开集 30）",
    )
    args = parser.parse_args()

    eval_set = load_eval_set(args.eval_set)
    expected_counts = (
        parse_category_counts(args.expected_counts) if args.expected_counts else None
    )
    problems = validate_eval_set(
        eval_set,
        args.vault,
        expected_counts=expected_counts,
        expected_total=args.expected_total,
    )
    if problems:
        for p in problems:
            print(f"[评估集校验失败] {p}", file=sys.stderr)
        raise SystemExit(1)

    modes = tuple(m.strip() for m in args.modes.split(",") if m.strip())
    out = run_eval(
        eval_set,
        vault=args.vault,
        base_date=date.fromisoformat(args.date),
        k=args.k,
        modes=modes,
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"结果已写入 {args.json}")

    print("配置:", json.dumps(out["config"], ensure_ascii=False))
    print(format_markdown(out))
    for mode in ("keyword", "hybrid", "vector"):
        m = out["modes"].get(mode)
        if not m:
            continue
        print(
            f"[{mode}] 未全命中题号={m['missed_ids']} 引用错={m['citation_wrong_ids']} "
            f"无依据误放={m['no_evidence_false_accept_ids']} 支持题误拒={m['support_false_reject_ids']} "
            f"冲突错={m['conflict_wrong_ids']}"
        )
        if args.calibrate:
            print(f"[{mode}] 校准分布={json.dumps(m['calibration'], ensure_ascii=False)}")
            cov = m["calibration"]["coverage"]
            print(
                f"[{mode}] 覆盖率分布：支持题最低={cov['supported_min']}({cov['supported_min_ids']}) "
                f"无依据题={cov['no_evidence_coverages']}"
            )


if __name__ == "__main__":
    main()
