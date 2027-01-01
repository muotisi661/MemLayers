"""M3 段3 投喂判定测试：6 条规则 fixture（层级 + 理由关键词）+ apply 落盘 + L0 满挤掉建议。"""

from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import app

client = TestClient(app)


# ---------- 规则引擎 fixture：每条规则一例，断言层级与理由关键词 ----------

RULE_CASES = [
    pytest.param(
        "本地模型服务端口改为 8080，查法：curl http://localhost:8080/health",
        {
            "layer": "L1",
            "kind": "facts",
            "rule": "perishable",
            "volatility": "state",
            "shelf_life_days": 30,
            "target_path": "memory/facts/",
        },
        ["易腐", "端口", "state", "30 天", "查法"],
        id="rule1-perishable-state",
    ),
    pytest.param(
        "以后都优先用 uv 装 Python 工具，不要再手动 pip 装",
        {
            "layer": "L0",
            "kind": "kernel",
            "rule": "constraint",
            "volatility": None,
            "shelf_life_days": None,
            "target_path": "kernel/KERNEL.md",
        },
        ["约束", "祈使", "L0 候选", "不自动挤"],
        id="rule2-constraint-kernel-candidate",
    ),
    pytest.param(
        "每周整理先跑 lint 看过期清单，再逐条复核，最后把失效条目归档",
        {
            "layer": "L1",
            "kind": "procedures",
            "rule": "procedure",
            "volatility": "stable",
            "shelf_life_days": None,
            "target_path": "memory/procedures/",
        },
        ["流程", "步骤", "stable"],
        id="rule3-procedure-stable",
    ),
    pytest.param(
        "OpenAI 官方 API 文档 https://platform.openai.com/docs 来源：官方文档",
        {
            "layer": "L2",
            "kind": "references",
            "rule": "longform",
            "volatility": "stable",
            "shelf_life_days": None,
            "target_path": "references/",
        },
        ["长文", "链接", "出处", "references"],
        id="rule4-longform-link-source",
    ),
    pytest.param(
        "样本库今天补录了一条关于上下文快照的笔记",
        {
            "layer": "L1",
            "kind": "facts",
            "rule": "one_line_fact",
            "volatility": "external",
            "shelf_life_days": 90,
            "target_path": "memory/facts/",
        },
        ["一句话", "external", "90 天"],
        id="rule5-one-line-fact-external",
    ),
    pytest.param(
        "这是什么？",
        {
            "layer": "inbox",
            "kind": "inbox",
            "rule": "unclassifiable",
            "volatility": None,
            "shelf_life_days": None,
            "target_path": "inbox/",
        },
        ["判不了", "疑问", "待归并", "缺少"],
        id="rule6-unclassifiable-question",
    ),
]


@pytest.mark.parametrize("content, expected, keywords", RULE_CASES)
def test_rule_decision_layer_and_reason_keywords(content, expected, keywords):
    r = client.post("/feed", json={"content": content})
    assert r.status_code == 200
    data = r.json()
    for key in ("layer", "kind", "rule", "volatility", "shelf_life_days"):
        assert data[key] == expected[key], f"{key}: {data[key]} != {expected[key]}"
    assert data["target_path"].startswith(expected["target_path"])
    for kw in keywords:
        assert kw in data["reason"], f"理由缺少关键词 {kw!r}: {data['reason']}"
    # 默认只判定不落盘
    assert data["apply_requested"] is False
    assert data["applied"] is False and data["written_path"] is None
    assert client.get("/layers").json()["total_entries"] == 14


def test_longform_by_length_over_800():
    content = "资料正文内容说明。" * 100  # 900 字，无链接
    data = client.post("/feed", json={"content": content}).json()
    assert data["layer"] == "L2" and data["kind"] == "references" and data["rule"] == "longform"
    assert "800" in data["reason"]


def test_short_snippet_goes_inbox_with_missing_info_reason():
    data = client.post("/feed", json={"content": "嗯"}).json()
    assert data["layer"] == "inbox" and data["kind"] == "inbox"
    assert "过短" in data["reason"] and "缺少" in data["reason"]
    empty = client.post("/feed", json={"content": "   "}).json()
    assert empty["layer"] == "inbox" and "为空" in empty["reason"]


def test_feed_requires_content_422():
    assert client.post("/feed", json={}).status_code == 422
    assert client.post("/feed", json={"content": "x", "apply": "maybe"}).status_code == 422


def test_sample_vault_entries_are_classifiable():
    """sample-vault 14 篇正文投喂判定：都有明确层级与理由，不进 inbox。"""
    from backend.rules import classify

    sample = Path(__file__).resolve().parent.parent / "sample-vault"
    md_files = sorted(sample.rglob("*.md"))
    assert len(md_files) == 14
    for path in md_files:
        text = path.read_text(encoding="utf-8")
        body = text.split("---", 2)[-1].strip() if text.startswith("---") else text.strip()
        d = classify(body)
        assert d.layer in {"L0", "L1", "L2"}
        assert d.reason and d.target_path


# ---------- apply=true 写入沙盒 ----------


def test_apply_true_writes_entry_visible_via_memories():
    content = "本地测试服务端口改为 9090，查法：curl http://localhost:9090/health"
    r = client.post("/feed", json={"content": content, "title": "测试服务端口", "apply": True})
    data = r.json()
    assert data["applied"] is True
    written = data["written_path"]
    assert written == "memory/facts/测试服务端口.md"

    detail = client.get(f"/memories/{written}").json()
    assert detail["warnings"] == []
    assert detail["title"] == "测试服务端口"
    assert detail["verified"] == date.today().isoformat()
    assert detail["tags"] == ["fact"]
    assert content in detail["content"]
    import os

    raw = (Path(os.environ["MEMLAYERS_SANDBOX_DIR"]) / written).read_text(encoding="utf-8")
    assert "volatility: state" in raw and "shelf_life_days: 30" in raw
    # 沙盒 /layers 计入新条目
    assert client.get("/layers").json()["total_entries"] == 15
    l1 = client.get("/memories", params={"layer": "L1"}).json()
    assert l1["count"] == 10


def test_apply_twice_creates_unique_paths():
    content = "样本库今天补录了一条关于上下文快照的笔记"
    first = client.post("/feed", json={"content": content, "apply": True}).json()
    second = client.post("/feed", json={"content": content, "apply": True}).json()
    assert first["written_path"] != second["written_path"]
    assert second["written_path"].endswith("-2.md")
    assert client.get(f"/memories/{first['written_path']}").status_code == 200
    assert client.get(f"/memories/{second['written_path']}").status_code == 200


def test_apply_inbox_writes_to_inbox_path():
    r = client.post("/feed", json={"content": "这是什么？", "apply": True})
    data = r.json()
    assert data["applied"] is True
    assert data["written_path"].startswith("inbox/")
    assert client.get(f"/memories/{data['written_path']}").status_code == 200


# ---------- L0 未满：追加到 KERNEL.md；L0 满：只给挤掉建议、不写 ----------


def test_l0_candidate_appends_when_not_full():
    content = "以后都先写测试再改实现"
    data = client.post("/feed", json={"content": content, "apply": True}).json()
    assert data["layer"] == "L0" and data["applied"] is True
    assert data["written_path"] == "kernel/KERNEL.md"
    assert data["l0"]["full"] is False
    assert data["l0"]["limit"] == 2200
    assert data["l0"]["chars_after"] <= 2200

    detail = client.get("/memories/kernel/KERNEL.md").json()
    assert f"- {content}" in detail["content"]
    assert detail["warnings"] == []
    assert detail["content"].count("- 用户林小满") == 1  # 原有内容保留


def _make_full_l0_source(tmp_path, monkeypatch, *, kernel_verified="2026-12-20", same_chars=False):
    """构造 L0（KERNEL.md）接近 2200 上限的源 vault。"""
    src = tmp_path / "fullsrc"
    (src / "kernel").mkdir(parents=True)
    if same_chars:
        # user.md 与 KERNEL.md 正文等长，只差 verified（测并列时按最久未验证排序）
        header_k = "---\ntags: [kernel]\nverified: 2026-12-25\n---\n\n# 内核\n\n"
        header_u = "---\ntags: [user]\nverified: 2026-01-01\n---\n\n# 用户\n\n"
        body = ""
        i = 0
        while len(body) < 2130:
            body += f"- 占位行AAA{i:03d}\n"
            i += 1
        (src / "kernel/KERNEL.md").write_text(header_k + body, encoding="utf-8")
        (src / "kernel/user.md").write_text(header_u + body, encoding="utf-8")
    else:
        header = f"---\ntags: [kernel]\nverified: {kernel_verified}\n---\n\n# 内核记忆\n\n"
        body = ""
        i = 0
        while len(body) < 2130:
            body += f"- 长期约束占位{i:03d}\n"
            i += 1
        (src / "kernel/KERNEL.md").write_text(header + body, encoding="utf-8")
        (src / "kernel/user.md").write_text(
            "---\ntags: [user]\nverified: 2026-01-01\n---\n\n# 用户画像\n\n用户，26 岁。\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("MEMLAYERS_VAULT", str(src))
    return src


def _l0_kernel_chars() -> int:
    layers = {row["layer"]: row for row in client.get("/layers").json()["layers"]}
    return next(s["chars"] for s in layers["L0"]["subitems"] if s["id"] == "kernel/KERNEL.md")


def test_l0_full_returns_eviction_suggestion_and_does_not_write(tmp_path, monkeypatch):
    _make_full_l0_source(tmp_path, monkeypatch)
    current = _l0_kernel_chars()
    assert current <= 2200
    # 构造一条会让 KERNEL.md 超限的约束
    content = "以后都必须" + "先写测试再改实现" * ((2200 - current) // 8 + 1)
    assert current + 1 + 2 + len(content) > 2200
    before = client.get("/memories/kernel/KERNEL.md").json()["content"]

    data = client.post("/feed", json={"content": content, "apply": True}).json()
    assert data["layer"] == "L0"
    assert data["applied"] is False and data["written_path"] is None
    assert data["l0"]["full"] is True
    assert data["l0"]["chars_after"] > 2200
    ev = data["l0"]["eviction"]
    assert ev["auto_evict"] is False
    assert ev["suggested"]["id"] == "kernel/KERNEL.md"  # 占用最大
    assert [c["id"] for c in ev["candidates"]] == ["kernel/KERNEL.md", "kernel/user.md"]
    assert "L0 已满" in data["reason"] and "不自动挤" in data["reason"]
    assert any("L0 已满" in w for w in data["warnings"])
    # 没有写入
    assert client.get("/memories/kernel/KERNEL.md").json()["content"] == before


def test_l0_full_tiebreak_oldest_verified_when_same_chars(tmp_path, monkeypatch):
    _make_full_l0_source(tmp_path, monkeypatch, same_chars=True)
    current = _l0_kernel_chars()
    content = "以后都必须" + "先写测试再改实现" * ((2200 - current) // 8 + 1)
    data = client.post("/feed", json={"content": content}).json()
    assert data["l0"]["full"] is True
    ev = data["l0"]["eviction"]
    c = ev["candidates"]
    assert c[0]["chars"] == c[1]["chars"]  # 并列时按最久未验证（age_days 大）优先
    assert c[0]["id"] == "kernel/user.md" and c[0]["age_days"] > c[1]["age_days"]
    assert ev["suggested"]["id"] == "kernel/user.md"
    assert ev["auto_evict"] is False
