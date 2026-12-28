"""M3 段3 沙盒副本测试：启动复制、只读接口读沙盒、写只落沙盒、reset 恢复原件。"""

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import app

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
client = TestClient(app)


def _snapshot(root: Path) -> dict[str, str]:
    """目录内全部文件的相对路径 → sha256，用于证明源未被改写。"""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_sandbox_initialized_as_copy_of_source():
    r = client.get("/sandbox")
    assert r.status_code == 200
    data = r.json()
    assert data["active"] is True
    assert data["read_mode"] == "sandbox"
    assert data["entries"] == 12
    assert data["source"] == "sample-vault"


def test_sandbox_content_matches_source():
    client.get("/layers")  # 触发确保沙盒已初始化
    import os

    sandbox = Path(os.environ["MEMLAYERS_SANDBOX_DIR"])
    src_snapshot = _snapshot(SAMPLE_VAULT)
    box_snapshot = {k: v for k, v in _snapshot(sandbox).items() if k != ".memlayers-source"}
    assert box_snapshot == src_snapshot


def test_read_endpoints_read_sandbox_not_source(monkeypatch):
    """只读接口读沙盒：在沙盒里改内容/加文件，接口立刻反映，而源不变。"""
    import os

    sandbox = Path(os.environ["MEMLAYERS_SANDBOX_DIR"])
    client.get("/layers")
    (sandbox / "kernel/user.md").write_text(
        "---\ntags: [user]\nverified: 2026-12-28\n---\n\n# 用户画像\n\n沙盒里的新内容。\n",
        encoding="utf-8",
    )
    data = client.get("/memories/kernel/user.md").json()
    assert "沙盒里的新内容" in data["content"]
    # 源仍是原件
    assert "沙盒里的新内容" not in (SAMPLE_VAULT / "kernel/user.md").read_text(encoding="utf-8")
    # 新增一篇进沙盒即被 /layers 计入
    (sandbox / "memory/facts/box-only.md").write_text(
        "---\ntags: [fact]\nverified: 2026-12-28\n---\n\n# 只在沙盒\n\n正文。\n",
        encoding="utf-8",
    )
    assert client.get("/layers").json()["total_entries"] == 13


def test_feed_apply_writes_only_sandbox_and_reset_restores():
    """写接口只写沙盒；reset 后沙盒即原件，源全程不变。"""
    before_src = _snapshot(SAMPLE_VAULT)
    assert client.get("/layers").json()["total_entries"] == 12

    r = client.post(
        "/feed",
        json={"content": "本地测试服务端口改为 9090，查法：curl http://localhost:9090/health", "apply": True},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["applied"] is True
    written = data["written_path"]
    assert written.startswith("memory/facts/")
    assert client.get(f"/memories/{written}").status_code == 200
    assert client.get("/layers").json()["total_entries"] == 13
    # 源逐字节未变
    assert _snapshot(SAMPLE_VAULT) == before_src

    # reset 一键恢复
    rr = client.post("/sandbox/reset")
    assert rr.status_code == 200
    rd = rr.json()
    assert rd["reset"] is True and rd["entries"] == 12
    assert client.get(f"/memories/{written}").status_code == 404
    assert client.get("/layers").json()["total_entries"] == 12
    import os

    sandbox = Path(os.environ["MEMLAYERS_SANDBOX_DIR"])
    box_snapshot = {k: v for k, v in _snapshot(sandbox).items() if k != ".memlayers-source"}
    assert box_snapshot == before_src


def test_reset_restores_modified_file():
    import os

    sandbox = Path(os.environ["MEMLAYERS_SANDBOX_DIR"])
    client.get("/layers")
    target = sandbox / "kernel/KERNEL.md"
    target.write_text("# 被改坏了\n", encoding="utf-8")
    assert "被改坏" in client.get("/memories/kernel/KERNEL.md").json()["content"]
    client.post("/sandbox/reset")
    assert "被改坏" not in client.get("/memories/kernel/KERNEL.md").json()["content"]
    assert target.read_text(encoding="utf-8") == (SAMPLE_VAULT / "kernel/KERNEL.md").read_text(encoding="utf-8")


def test_sandbox_dir_env_configurable_and_follows_source_change(tmp_path, monkeypatch):
    custom = tmp_path / "custom-sandbox" / "vault"
    monkeypatch.setenv("MEMLAYERS_SANDBOX_DIR", str(custom))
    assert client.get("/layers").json()["total_entries"] == 12
    assert custom.is_dir()
    assert (custom / "kernel/KERNEL.md").is_file()

    # 换源后沙盒自动重新复制（源标记不匹配）
    alt = tmp_path / "alt-source"
    (alt / "kernel").mkdir(parents=True)
    (alt / "kernel/KERNEL.md").write_text(
        "---\ntags: [kernel]\nverified: 2026-12-20\n---\n\n# 另一个源\n\n只有一条。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMLAYERS_VAULT", str(alt))
    assert client.get("/layers").json()["total_entries"] == 1
    assert client.get("/sandbox").json()["source"] == "alt-source"


def test_sandbox_same_as_source_rejected(monkeypatch):
    """沙盒与源相同/嵌套时拒绝服务，避免 reset 误删源。"""
    monkeypatch.setenv("MEMLAYERS_SANDBOX_DIR", str(SAMPLE_VAULT))
    r = client.get("/layers")
    assert r.status_code == 400
    assert "不能与源" in r.json()["detail"]

    nested = SAMPLE_VAULT / "nested-sandbox"
    monkeypatch.setenv("MEMLAYERS_SANDBOX_DIR", str(nested))
    assert client.get("/layers").status_code == 400
    assert not nested.exists()


def test_feed_title_cannot_escape_sandbox():
    """标题带 ../ 也只会生成沙盒内的文件名。"""
    import os

    sandbox = Path(os.environ["MEMLAYERS_SANDBOX_DIR"]).resolve()
    r = client.post(
        "/feed",
        json={"content": "样本库索引今天补录了一条说明", "title": "../../evil/..\\逃逸", "apply": True},
    )
    assert r.status_code == 200
    written = r.json()["written_path"]
    assert ".." not in written and written.startswith("memory/facts/")
    target = (sandbox / written).resolve()
    assert sandbox in target.parents
    assert target.is_file()
