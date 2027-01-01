"""M6 评估集定版与跑分脚本的测试（不加载真实 embedding 模型）。"""
from pathlib import Path

from eval.run_eval import (
    load_eval_set,
    parse_category_counts,
    score_question,
    summarize,
    validate_eval_set,
)
from tests.test_search import HashEmbedder

from backend.indexer import connect, rebuild_index

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_VAULT = REPO_ROOT / "sample-vault"


def test_eval_set_validates_schema_and_paths():
    data = load_eval_set()
    assert data["status"] == "finalized"
    assert validate_eval_set(data, SAMPLE_VAULT) == []
    questions = data["questions"]
    assert len(questions) == 32
    cats = [q["category"] for q in questions]
    assert cats.count("fact") == 12
    assert cats.count("cross") == 8
    assert cats.count("conflict") == 7
    assert cats.count("no_evidence") == 5


def test_validate_eval_set_custom_counts_and_total(tmp_path: Path):
    """题量与类型分布可配置；默认口径仍按公开集 32 题校验。"""
    (tmp_path / "a.md").write_text("# A\n", encoding="utf-8")
    data = {
        "version": "test",
        "questions": [
            {
                "id": "F01",
                "category": "fact",
                "question": "端口",
                "expected": [{"path": "a.md", "title_chain": ["A"]}],
            },
            {
                "id": "N01",
                "category": "no_evidence",
                "question": "天气",
                "expected": [],
            },
        ],
    }
    # 默认口径（32 题 / 12-8-7-5）不受影响：2 题集仍报错
    problems = validate_eval_set(data, tmp_path)
    assert any("题目总数应为 32" in p for p in problems)
    # 自定义分布通过
    assert (
        validate_eval_set(
            data, tmp_path, expected_counts={"fact": 1, "no_evidence": 1}
        )
        == []
    )
    # 自定义总数通过（分布仍按自定义）
    assert (
        validate_eval_set(
            data, tmp_path, expected_counts={"fact": 1}, expected_total=2
        )
        == []
    )
    # 分布不符时报错
    bad = validate_eval_set(data, tmp_path, expected_counts={"fact": 2})
    assert any("fact 应为 2 题" in p for p in bad)


def test_parse_category_counts():
    assert parse_category_counts("fact=8,cross=5,conflict=3,no_evidence=4") == {
        "fact": 8,
        "cross": 5,
        "conflict": 3,
        "no_evidence": 4,
    }
    for bad in ("fact", ""):
        try:
            parse_category_counts(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"应拒绝非法输入：{bad!r}")


def test_eval_set_expected_paths_and_title_chains_exist_in_index(tmp_path: Path):
    data = load_eval_set()
    db = tmp_path / "index.sqlite"
    rebuild_index(SAMPLE_VAULT, db_path=db, embedder=HashEmbedder())
    conn = connect(db)
    try:
        chunks = {
            (path, tuple(__import__("json").loads(title_chain)))
            for path, title_chain in conn.execute("SELECT path, title_chain FROM chunks")
        }
    finally:
        conn.close()
    for q in data["questions"]:
        for entry in q["expected"]:
            key = (entry["path"], tuple(entry["title_chain"]))
            assert key in chunks, f"{q['id']} 期望条目不在索引 chunk 中：{key}"


def _item(path, title_chain, **extra):
    item = {
        "path": path,
        "title_chain": title_chain,
        "score": 0.03,
        "vector_distance": 0.3,
        "conflict_group": None,
        "preferred": None,
        "conflict_with": None,
    }
    item.update(extra)
    return item


def test_score_question_recall_citation_and_no_evidence():
    q = {
        "id": "F01",
        "category": "fact",
        "question": "端口",
        "expected": [{"path": "a.md", "title_chain": ["端口"]}],
    }
    hit = {"results": [_item("a.md", ["端口"])], "low_confidence": False}
    row = score_question(q, hit)
    assert row["recall_at_5"] == 1.0 and row["citation_correct"] is True

    # 路径对但标题链不对 → 引用判错
    wrong_title = {"results": [_item("a.md", ["别的标题"])], "low_confidence": False}
    row2 = score_question(q, wrong_title)
    assert row2["recall_at_5"] == 1.0 and row2["citation_correct"] is False

    empty = {"results": [], "low_confidence": True}
    row3 = score_question(q, empty)
    assert row3["recall_at_5"] == 0.0 and row3["citation_correct"] is False

    nq = {"id": "N26", "category": "no_evidence", "question": "天气", "expected": []}
    nrow = score_question(nq, empty)
    assert nrow["recall_at_5"] is None and nrow["low_confidence"] is True


def test_score_question_conflict_requires_both_and_preferred():
    q = {
        "id": "C21",
        "category": "conflict",
        "question": "端口",
        "expected": [
            {"path": "old.md", "title_chain": ["旧"]},
            {"path": "new.md", "title_chain": ["新"]},
        ],
        "conflict": {"old": "old.md", "new": "new.md", "preferred": "new.md"},
    }
    ok = {
        "results": [
            _item(
                "old.md",
                ["旧"],
                conflict_group="port:old.md->new.md",
                preferred=False,
                conflict_with="new.md",
            ),
            _item(
                "new.md",
                ["新"],
                conflict_group="port:old.md->new.md",
                preferred=True,
                conflict_with="old.md",
            ),
        ],
        "low_confidence": False,
    }
    assert score_question(q, ok)["conflict_correct"] is True

    # 只命中一条 → 冲突处理不正确
    only_new = {"results": [ok["results"][1]], "low_confidence": False}
    assert score_question(q, only_new)["conflict_correct"] is False

    # preferred 标反 → 不正确
    swapped = {
        "results": [
            dict(ok["results"][0], preferred=True),
            dict(ok["results"][1], preferred=False),
        ],
        "low_confidence": False,
    }
    assert score_question(q, swapped)["conflict_correct"] is False

    # 冲突补入条目：不计入 top-5 召回/引用，但参与冲突处理正确率判定
    supplemented = {
        "results": [
            dict(ok["results"][1], conflict_supplement=False),
            dict(ok["results"][0], conflict_supplement=True),
        ],
        "low_confidence": False,
    }
    row = score_question(q, supplemented)
    assert row["recall_at_5"] == 0.5
    assert row["citation_correct"] is False
    assert row["conflict_correct"] is True


def test_summarize_aggregates_and_lists_problem_ids():
    rows = [
        {
            "id": "F01",
            "category": "fact",
            "recall_at_5": 1.0,
            "citation_correct": True,
            "conflict_correct": None,
            "low_confidence": False,
        },
        {
            "id": "F02",
            "category": "fact",
            "recall_at_5": 0.5,
            "citation_correct": False,
            "conflict_correct": None,
            "low_confidence": False,
        },
        {
            "id": "C01",
            "category": "conflict",
            "recall_at_5": 1.0,
            "citation_correct": True,
            "conflict_correct": True,
            "low_confidence": False,
        },
        {
            "id": "N01",
            "category": "no_evidence",
            "recall_at_5": None,
            "citation_correct": None,
            "conflict_correct": None,
            "low_confidence": True,
        },
        {
            "id": "N02",
            "category": "no_evidence",
            "recall_at_5": None,
            "citation_correct": None,
            "conflict_correct": None,
            "low_confidence": False,
        },
    ]
    s = summarize(rows)
    assert s["recall_at_5"] == 0.8333
    assert s["citation_accuracy"] == 0.6667
    assert s["no_evidence_refusal_rate"] == 0.5
    assert s["conflict_accuracy"] == 1.0
    assert s["missed_ids"] == ["F02"]
    assert s["citation_wrong_ids"] == ["F02"]
    assert s["no_evidence_false_accept_ids"] == ["N02"]
    assert s["support_false_reject_ids"] == []
