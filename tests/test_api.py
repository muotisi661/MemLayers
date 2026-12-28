"""M3 段1 API 测试：/layers 四层概览与 /memories 条目列表。"""

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import L0_CHAR_LIMIT, app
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
    # L0 上限与占用率
    l0 = by_layer["L0"]
    assert l0["limit"] == L0_CHAR_LIMIT == 2200
    assert l0["usage_rate"] == round(l0["chars"] / 2200, 4)
    # 非 L0 层不返回 limit/usage_rate
    assert "limit" not in by_layer["L1"]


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
