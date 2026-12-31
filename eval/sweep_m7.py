"""M7 段2 参数扫描：保鲜降权 stale 系数 × RRF k 全表（每组跑全 30 题）。

用法：
  python eval/sweep_m7.py --date 2026-12-31 --json eval/results/m7-seg2-sweep.json

口径：只临时覆盖 backend.search 的 FRESHNESS_FACTORS / RRF_K 两个默认值跑分，
每组重跑 30 题三模式；输出全表（不只最优），不改评估集与 sample-vault。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import backend.search as search_mod  # noqa: E402
import eval.run_eval as run_eval_mod  # noqa: E402

STALE_FACTORS = (0.5, 0.7, 0.85, 1.0)
RRF_KS = (30, 60, 100)
MODES = ("keyword", "hybrid", "vector")
# 本段验收口径：这三项不得低于 1.0
MUST_BE_ONE = ("conflict_accuracy", "no_evidence_refusal_rate")


def sweep(eval_set: dict, vault: Path, base_date: date, embedder) -> list[dict]:
    """遍历 stale 系数 × RRF k，返回每组三模式指标与未命中题号。"""
    results: list[dict] = []
    for stale in STALE_FACTORS:
        for rrf_k in RRF_KS:
            factors = {"fresh": 1.0, "aging": 0.9, "stale": stale, "missing": 1.0}
            search_mod.FRESHNESS_FACTORS = factors
            search_mod.RRF_K = rrf_k
            run_eval_mod.FRESHNESS_FACTORS = factors
            run_eval_mod.RRF_K = rrf_k
            out = run_eval_mod.run_eval(
                eval_set, vault=vault, base_date=base_date, embedder=embedder
            )
            entry = {"stale": stale, "rrf_k": rrf_k, "modes": {}}
            for mode in MODES:
                m = out["modes"][mode]
                entry["modes"][mode] = {
                    "recall_at_5": m["recall_at_5"],
                    "full_hit_rate": m["full_hit_rate"],
                    "citation_accuracy": m["citation_accuracy"],
                    "no_evidence_refusal_rate": m["no_evidence_refusal_rate"],
                    "conflict_accuracy": m["conflict_accuracy"],
                    "missed_ids": m["missed_ids"],
                    "citation_wrong_ids": m["citation_wrong_ids"],
                    "support_false_reject_ids": m["support_false_reject_ids"],
                    "p50_latency_ms": m["p50_latency_ms"],
                }
            results.append(entry)
            print(
                f"stale={stale} rrf_k={rrf_k} "
                + " ".join(
                    f"{mode}[R={entry['modes'][mode]['recall_at_5']} "
                    f"C={entry['modes'][mode]['conflict_accuracy']} "
                    f"N={entry['modes'][mode]['no_evidence_refusal_rate']} "
                    f"miss={entry['modes'][mode]['missed_ids']}]"
                    for mode in MODES
                )
            )
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="M7 段2 参数扫描（stale 系数 × RRF k）")
    parser.add_argument("--date", type=str, default="2026-12-31")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()

    from backend.embedding import FastEmbedder

    eval_set = run_eval_mod.load_eval_set()
    problems = run_eval_mod.validate_eval_set(eval_set, run_eval_mod.DEFAULT_VAULT)
    if problems:
        raise SystemExit("评估集校验失败：" + "; ".join(problems))
    results = sweep(
        eval_set, run_eval_mod.DEFAULT_VAULT, date.fromisoformat(args.date), FastEmbedder()
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps({"date": args.date, "grid": results}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"扫描结果已写入 {args.json}")


if __name__ == "__main__":
    main()
