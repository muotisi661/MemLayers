"""M3 段4 dream 归并测试：冲突检测、预览不落盘、改写原句不留补丁、apply 只写沙盒、reset 恢复。"""

import hashlib
import os
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import app
from backend.dream import ports_of
SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
client = TestClient(app)

OLD_ID = "kernel/KERNEL.md"
NEW_ID = "memory/facts/local-model-port.md"
OLD_SENTENCE = "- 本地模型服务端口 11434（旧记录，待 dream 归并修正）。"
NEW_SENTENCE = "- 本地模型服务端口 8080。"


def _snapshot(root: Path) -> dict[str, str]:
    """目录内全部文件的相对路径 → sha256，用于证明源/沙盒未被改写。"""
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def test_ports_of_does_not_cross_newline():
    """端口提取不跨行：…端口\\n2026-12 不会把年份当端口。"""
    assert ports_of("# 本地模型服务端口\n\n2026-12 改走 8080 端口。") == ["8080"]


def test_preview_auto_detects_port_conflict_without_writing():
    """自动检测样本库冲突对；返回旧句→新句 diff 与受影响文件；不落盘、源不变。"""
    client.get("/layers")  # 触发沙盒初始化
    before_src = _snapshot(SAMPLE_VAULT)
    before_box = _snapshot(_sandbox())

    r = client.post("/dream/preview", json={})
    assert r.status_code == 200
    data = r.json()
    assert data["conflict"] is True
    assert data["mode"] == "auto"
    assert data["applied"] is False
    assert data["conflicts"] == [
        {"old_id": OLD_ID, "new_id": NEW_ID, "kind": "port", "old_value": "11434", "new_value": "8080"}
    ]
    rw = data["rewrites"][0]
    assert rw["target_id"] == OLD_ID and rw["source_id"] == NEW_ID
    assert rw["old_value"] == "11434" and rw["new_value"] == "8080"
    assert rw["old_sentence"] == OLD_SENTENCE
    # 改写原句不留补丁：旧端口与「旧记录/待 dream 归并修正」都不再出现
    assert rw["new_sentence"] == NEW_SENTENCE
    assert "11434" not in rw["new_sentence"]
    assert "旧记录" not in rw["new_sentence"] and "归并" not in rw["new_sentence"]
    assert "verified" in rw["reason"] and "8080" in rw["reason"]
    assert rw["verified_before"] == "2026-12-20"
    assert rw["verified_after"] == "2026-12-25"
    assert data["affected_files"] == [OLD_ID]
    diff = data["files"][0]["diff"]
    assert "-" + OLD_SENTENCE in diff
    assert "+" + NEW_SENTENCE in diff
    assert "-verified: 2026-12-20" in diff and "+verified: 2026-12-25" in diff

    # 预览不落盘：沙盒与源逐字节未变
    assert _snapshot(_sandbox()) == before_box
    assert _snapshot(SAMPLE_VAULT) == before_src
    assert "11434" in client.get(f"/memories/{OLD_ID}").json()["content"]


def test_preview_explicit_ids_order_independent():
    """显式传入两条 id（倒序也认 verified 较新者为新）。"""
    for ids in ([OLD_ID, NEW_ID], [NEW_ID, OLD_ID]):
        data = client.post("/dream/preview", json={"ids": ids}).json()
        assert data["mode"] == "explicit"
        assert data["conflict"] is True
        assert data["rewrites"][0]["target_id"] == OLD_ID
        assert data["rewrites"][0]["new_value"] == "8080"
        assert data["affected_files"] == [OLD_ID]


def test_preview_without_conflict_returns_empty():
    """端口一致/无端口的显式对：不报冲突，不改文件。"""
    r = client.post("/dream/preview", json={"ids": [OLD_ID, "kernel/user.md"]})
    assert r.status_code == 200
    data = r.json()
    assert data["conflict"] is False
    assert data["rewrites"] == []
    assert data["affected_files"] == []
    assert data["warnings"]


def test_dream_request_validation():
    """ids 数量错/重复 → 422；不存在或路径穿越 → 404。"""
    assert client.post("/dream/preview", json={"ids": [OLD_ID]}).status_code == 422
    assert client.post("/dream/preview", json={"ids": [OLD_ID, OLD_ID]}).status_code == 422
    assert client.post("/dream/preview", json={"ids": [OLD_ID, "  "]}).status_code == 422
    assert client.post("/dream/preview", json={"ids": [OLD_ID, "nope/missing.md"]}).status_code == 404
    assert client.post("/dream/apply", json={"ids": ["../sample-vault/kernel/KERNEL.md", NEW_ID]}).status_code == 404


def test_apply_rewrites_sandbox_and_reset_restores():
    """apply 写沙盒并返回回执；/memories 查 KERNEL 不再含 11434；reset 恢复原件；源不变。"""
    before_src = _snapshot(SAMPLE_VAULT)
    client.get("/layers")

    r = client.post("/dream/apply", json={})
    assert r.status_code == 200
    data = r.json()
    assert data["applied"] is True
    assert data["receipt"]["changed_count"] == 1
    assert data["receipt"]["changed_paths"] == [OLD_ID]
    assert data["receipt"]["restore"] == "POST /sandbox/reset"
    changed = data["changed_files"][0]
    assert changed["path"] == OLD_ID
    assert changed["old_sentence"] == OLD_SENTENCE
    assert changed["new_sentence"] == NEW_SENTENCE
    assert NEW_SENTENCE.strip() in changed["after_snippet"]
    assert "11434" not in changed["after_snippet"]

    detail = client.get(f"/memories/{OLD_ID}").json()
    assert "11434" not in detail["content"]
    assert "8080" in detail["content"]
    assert detail["verified"] == "2026-12-25"
    # 源原件逐字节未变
    assert _snapshot(SAMPLE_VAULT) == before_src

    # 已改写后再次 apply 无冲突可改
    again = client.post("/dream/apply", json={}).json()
    assert again["applied"] is False
    assert again["changed_files"] == []

    # reset 一键恢复
    assert client.post("/sandbox/reset").json()["reset"] is True
    restored = client.get(f"/memories/{OLD_ID}").json()
    assert "11434" in restored["content"]
    assert "旧记录，待 dream 归并修正" in restored["content"]
    assert restored["verified"] == "2026-12-20"
    box_snapshot = {k: v for k, v in _snapshot(_sandbox()).items() if k != ".memlayers-source"}
    assert box_snapshot == before_src


def test_apply_preserves_line_endings():
    """apply 改写后保持原文件行尾（Windows 检出 CRLF / Linux 检出 LF 都不翻转）。"""
    src_raw = (SAMPLE_VAULT / OLD_ID).read_bytes()
    is_crlf = src_raw.count(b"\r\n") == src_raw.count(b"\n") > 0
    orig_eol = "\r\n" if is_crlf else "\n"
    client.post("/dream/apply", json={})
    raw = (_sandbox() / OLD_ID).read_bytes()
    text = raw.decode("utf-8")
    assert NEW_SENTENCE + orig_eol in text
    # 全文行尾一致，没有混入另一种换行符
    if is_crlf:
        assert raw.count(b"\n") == raw.count(b"\r\n") > 0
    else:
        assert b"\r\n" not in raw


def test_apply_no_conflict_is_noop():
    """无冲突时 apply 不改任何文件。"""
    client.get("/layers")
    before_box = _snapshot(_sandbox())
    data = client.post("/dream/apply", json={"ids": [OLD_ID, "kernel/user.md"]}).json()
    assert data["applied"] is False
    assert data["changed_files"] == []
    assert data["message"]
    assert _snapshot(_sandbox()) == before_box
