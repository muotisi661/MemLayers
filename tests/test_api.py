"""M3 段1 API 测试：/layers 四层概览与 /memories 条目列表。"""

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import L0_KERNEL_LIMIT, L0_USER_LIMIT, app
from backend.parser import parse_vault

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
client = TestClient(app)


# ---------- /layers ----------


def test_layers_counts_and_chars():
    r = client.get("/layers")
    assert r.status_code == 200
    data = r.json()
    assert data["total_entries"] == 12
    by_layer = {row["layer"]: row for row in data["layers"]}
    assert list(by_layer) == ["L0", "L1", "L2", "L3"]
    # sample-vault: L0=2(kernel/KERNEL.md + kernel/user.md) L1=7 L2=2 L3=1
    assert by_layer["L0"]["count"] == 2
    assert by_layer["L1"]["count"] == 7
    assert by_layer["L2"]["count"] == 2
    assert by_layer["L3"]["count"] == 1
    # chars 与 parser 口径一致：各层正文 strip 长度之和
    entries = parse_vault(SAMPLE_VAULT, today=date.today())
    for layer, row in by_layer.items():
        expected = sum(len(e.content.strip()) for e in entries if e.layer.value == layer)
        assert row["chars"] == expected
    # L0：两个子项各自配额（KERNEL 2200 / user 1375）与合计占用率
    l0 = by_layer["L0"]
    assert L0_KERNEL_LIMIT == 2200 and L0_USER_LIMIT == 1375
    subs = {s["id"]: s for s in l0["subitems"]}
    assert set(subs) == {"kernel/KERNEL.md", "kernel/user.md"}
    assert subs["kernel/KERNEL.md"]["limit"] == 2200
    assert subs["kernel/user.md"]["limit"] == 1375
    for sub in subs.values():
        assert set(sub) == {"id", "chars", "limit", "usage_rate"}
        assert sub["usage_rate"] == round(sub["chars"] / sub["limit"], 4)
    assert sum(s["chars"] for s in subs.values()) == l0["chars"]
    assert l0["limit"] == 3575
    assert l0["usage_rate"] == round(l0["chars"] / 3575, 4)
    # 非 L0 层不返回 limit/usage_rate/subitems
    assert "limit" not in by_layer["L1"]
    assert "subitems" not in by_layer["L1"]


# ---------- /memories ----------


def test_memories_layer_l1():
    r = client.get("/memories", params={"layer": "L1"})
    assert r.status_code == 200
    data = r.json()
    assert data["layer"] == "L1"
    assert data["count"] == 7 == len(data["items"])
    ids = [it["id"] for it in data["items"]]
    assert all(i.startswith("memory/") for i in ids)
    assert ids == sorted(ids)
    item = next(it for it in data["items"] if it["id"] == "memory/facts/local-model-port.md")
    assert item["title"] == "本地模型服务端口"
    assert item["tags"] == ["fact", "local-model"]
    assert item["verified"] == "2026-12-25"
    assert set(item) == {"id", "title", "tags", "verified", "freshness"}
    assert item["freshness"] in {"fresh", "aging", "stale", "missing"}


def test_memories_without_layer_returns_all():
    data = client.get("/memories").json()
    assert data["layer"] is None
    assert data["count"] == 12 == len(data["items"])


def test_memories_invalid_layer_422():
    r = client.get("/memories", params={"layer": "L9"})
    assert r.status_code == 422


# ---------- 环境变量 vault 覆盖 + freshness 现算 ----------


def test_vault_env_override_and_freshness_today(tmp_path, monkeypatch):
    today = date.today()
    (tmp_path / "kernel").mkdir()
    (tmp_path / "kernel/KERNEL.md").write_text(
        f"---\ntags: [kernel]\nverified: {today.isoformat()}\n---\n\n# 内核\n\n一行。\n",
        encoding="utf-8",
    )
    (tmp_path / "memory/facts").mkdir(parents=True)
    (tmp_path / "memory/facts/old.md").write_text(
        f"---\ntags: [fact]\nverified: {(today - timedelta(days=200)).isoformat()}\n---\n\n# 旧\n\n正文。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMLAYERS_VAULT", str(tmp_path))

    layers = {row["layer"]: row for row in client.get("/layers").json()["layers"]}
    assert layers["L0"]["count"] == 1
    assert layers["L1"]["count"] == 1

    items = {it["id"]: it for it in client.get("/memories", params={"layer": "L1"}).json()["items"]}
    assert items["memory/facts/old.md"]["freshness"] == "stale"
    l0 = client.get("/memories", params={"layer": "L0"}).json()["items"][0]
    assert l0["freshness"] == "fresh"


# ---------- /memories/{id} 详情 ----------


def test_memory_detail_l1():
    r = client.get("/memories/memory/facts/local-model-port.md")
    assert r.status_code == 200
    data = r.json()
    assert set(data) == {"id", "title", "tags", "verified", "freshness", "content", "path", "warnings"}
    assert data["id"] == data["path"] == "memory/facts/local-model-port.md"
    assert data["title"] == "本地模型服务端口"
    assert "8080" in data["content"]
    assert data["warnings"] == []


def test_memory_detail_nested_l0_path():
    r = client.get("/memories/kernel/KERNEL.md")
    assert r.status_code == 200
    data = r.json()
    assert data["id"] == "kernel/KERNEL.md"
    assert "内核记忆" in data["content"]
    assert data["warnings"] == []


def test_memory_detail_not_found_404():
    r = client.get("/memories/memory/facts/does-not-exist.md")
    assert r.status_code == 404
    assert "记忆不存在" in r.json()["detail"]
    # 目录穿越同样匹配不到任何条目
    assert client.get("/memories/..%2F..%2FREADME.md").status_code == 404


def test_memory_detail_surfaces_warnings(tmp_path, monkeypatch):
    (tmp_path / "memory/facts").mkdir(parents=True)
    (tmp_path / "memory/facts/future.md").write_text(
        "---\ntags: [fact]\nverified: 2099-01-01\n---\n\n# 未来日期\n\n正文。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMLAYERS_VAULT", str(tmp_path))
    data = client.get("/memories/memory/facts/future.md").json()
    assert any("未来日期" in w for w in data["warnings"])


# ---------- /freshness 时间轴现算 ----------


def test_freshness_default_today():
    today = date.today()
    data = client.get("/freshness").json()
    assert data["at"] == today.isoformat()
    assert data["count"] == 12 == len(data["items"])
    assert all(set(it) == {"id", "layer", "verified", "age_days", "freshness"} for it in data["items"])


def test_freshness_explicit_at_recomputes():
    at = date(2027, 1, 15)
    data = client.get("/freshness", params={"at": at.isoformat()}).json()
    assert data["at"] == "2027-01-15"
    by_id = {it["id"]: it for it in data["items"]}
    port = by_id["memory/facts/local-model-port.md"]
    assert port["layer"] == "L1"
    assert port["verified"] == "2026-12-25"
    assert port["age_days"] == (at - date(2026, 12, 25)).days == 21
    assert port["freshness"] == "fresh"
    # 08-14 距 2027-01-15 已超 90 天
    gpu = by_id["memory/facts/gpu-plan.md"]
    assert gpu["age_days"] == (at - date(2026, 8, 14)).days
    assert gpu["freshness"] == "stale"
    # 11-02 距 74 天，落在 aging
    lin = by_id["memory/user-profiles/lin-xiaoman.md"]
    assert lin["age_days"] == 74 and lin["freshness"] == "aging"
    # 无 verified：age_days=None，freshness=missing
    emb = by_id["memory/facts/embedding-choice.md"]
    assert emb["verified"] is None and emb["age_days"] is None
    assert emb["freshness"] == "missing"


def test_freshness_far_future_turns_stale():
    at = date(2027, 6, 1)
    by_id = {it["id"]: it for it in client.get("/freshness", params={"at": at.isoformat()}).json()["items"]}
    port = by_id["memory/facts/local-model-port.md"]
    assert port["age_days"] == (at - date(2026, 12, 25)).days
    assert port["freshness"] == "stale"


def test_freshness_bad_at_422():
    assert client.get("/freshness", params={"at": "2027/01/15"}).status_code == 422
    assert client.get("/freshness", params={"at": "2027-13-01"}).status_code == 422
    assert client.get("/freshness", params={"at": "not-a-date"}).status_code == 422
