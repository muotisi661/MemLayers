"""优化段3 测试：跨进程写锁（进程内 RLock 保留 + 沙盒目录文件锁）。

覆盖：
- 双进程互斥：子进程持锁期间另一个子进程必须等它释放后才进入（日志顺序严格串行）；
- 超时明确报错：持锁子进程占锁时，write_lock(timeout=...) 抛 LockTimeoutError（含超时秒数与锁文件路径），
  MEMLAYERS_LOCK_TIMEOUT 环境变量生效，释放后可立即获取；
- REST / MCP / CLI 三入口共用同一把跨进程锁：/feed 与 ingest approve 返回 503 中文错误、
  MCP feed_memory 转 ToolError、CLI approve 退出码 1 并有明确错误；
- 进程内可重入保留：同线程嵌套 write_lock 不自锁，异常后锁正常释放。
"""

import asyncio
import os
import queue
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp.client import Client

from backend import app as api
from backend import ingest
from backend.app import app
from backend.mcp_server import create_server
from backend.write_lock import (
    LockTimeoutError,
    lock_file_path,
    write_lock,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
client = TestClient(app)

# 子进程：抢锁成功后打印 LOCKED，持锁 seconds 秒；可选把 start/end 时间写进日志
_CHILD_HOLD = (
    "import sys, time\n"
    "from backend.write_lock import write_lock\n"
    "secs = float(sys.argv[1])\n"
    "log = sys.argv[2] if len(sys.argv) > 2 else ''\n"
    "tag = sys.argv[3] if len(sys.argv) > 3 else ''\n"
    "with write_lock(timeout=30):\n"
    "    if log:\n"
    "        with open(log, 'a', encoding='utf-8') as fh:\n"
    "            fh.write(f'{tag} start {time.time():.6f}\\n')\n"
    "    print('LOCKED', flush=True)\n"
    "    time.sleep(secs)\n"
    "    if log:\n"
    "        with open(log, 'a', encoding='utf-8') as fh:\n"
    "            fh.write(f'{tag} end {time.time():.6f}\\n')\n"
)


def _spawn_child(seconds: float, log: str = "", tag: str = "", env: dict | None = None):
    full_env = {**os.environ, "PYTHONIOENCODING": "utf-8", **(env or {})}
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_HOLD, str(seconds), log, tag],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    lines: queue.Queue[str] = queue.Queue()

    def _reader():
        lines.put(proc.stdout.readline())

    threading.Thread(target=_reader, daemon=True).start()
    return proc, lines


def _wait_locked(proc, lines, timeout: float = 30.0) -> None:
    try:
        line = lines.get(timeout=timeout)
    except queue.Empty:
        proc.kill()
        proc.wait(timeout=10)
        raise AssertionError("子进程未在超时内拿到写锁") from None
    if line.strip() != "LOCKED":
        proc.kill()
        proc.wait(timeout=10)
        raise AssertionError(f"子进程启动失败：{line!r} / {proc.stderr.read()}")


@contextmanager
def held_lock(seconds: float = 15.0, env: dict | None = None):
    """上下文：子进程持有跨进程写锁，退出时终止子进程释放锁。"""
    proc, lines = _spawn_child(seconds, env=env)
    try:
        _wait_locked(proc, lines)
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                proc.kill()
                proc.wait(timeout=10)


def test_lock_file_default_next_to_sandbox():
    from backend.sandbox import sandbox_dir

    assert lock_file_path() == sandbox_dir().parent / ".memlayers-write.lock"


def test_cross_process_lock_blocks_and_times_out(monkeypatch):
    with held_lock():
        start = time.monotonic()
        with pytest.raises(LockTimeoutError) as excinfo:
            with write_lock(timeout=0.3):
                pass  # pragma: no cover
        elapsed = time.monotonic() - start
        message = str(excinfo.value)
        assert "等待跨进程写锁超时" in message
        assert "0.3" in message
        assert str(lock_file_path()) in message
        assert "MEMLAYERS_LOCK_TIMEOUT" in message
        assert 0.25 <= elapsed < 5.0, f"应在超时附近放弃等待，实际 {elapsed:.2f}s"
        assert lock_file_path().is_file()

        # 环境变量超时同样生效
        monkeypatch.setenv("MEMLAYERS_LOCK_TIMEOUT", "0.15")
        start = time.monotonic()
        with pytest.raises(LockTimeoutError):
            with write_lock():
                pass  # pragma: no cover
        assert time.monotonic() - start < 5.0

    # 子进程终止后锁已释放：可立即获取
    with write_lock(timeout=2):
        pass


def test_cross_process_mutual_exclusion_serializes_writers(tmp_path):
    """两个子进程竞争同一把文件锁：后进入者的 start 必须晚于先进入者的 end。"""
    log = tmp_path / "order.log"
    proc_a, lines_a = _spawn_child(1.2, str(log), "A")
    try:
        _wait_locked(proc_a, lines_a)
        proc_b, lines_b = _spawn_child(0.2, str(log), "B")
        try:
            _wait_locked(proc_b, lines_b, timeout=30)
            proc_b.wait(timeout=15)
        finally:
            if proc_b.poll() is None:  # pragma: no cover
                proc_b.kill()
                proc_b.wait(timeout=10)
        proc_a.wait(timeout=15)
    finally:
        if proc_a.poll() is None:  # pragma: no cover
            proc_a.kill()
            proc_a.wait(timeout=10)

    entries = [line.split() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [(e[0], e[1]) for e in entries] == [
        ("A", "start"),
        ("A", "end"),
        ("B", "start"),
        ("B", "end"),
    ]
    times = {f"{e[0]} {e[1]}": float(e[2]) for e in entries}
    assert times["B start"] >= times["A end"], "B 在 A 持锁期间进入，跨进程互斥失效"


def test_rest_feed_and_approve_return_503_on_lock_timeout(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_LOCK_TIMEOUT", "0.2")
    with held_lock():
        resp = client.post("/feed", json={"content": "本地端口是 8080", "apply": True})
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert "等待跨进程写锁超时" in detail and "MEMLAYERS_LOCK_TIMEOUT" in detail

        resp = client.post("/dream/preview", json={})
        assert resp.status_code == 503
        assert "等待跨进程写锁超时" in resp.json()["detail"]

        task = ingest.create_ingest(text="待审区跨进程锁测试：本地端口是 8080", vault=api.get_vault_dir())
        resp = client.post(f"/ingest/{task['id']}/approve")
        assert resp.status_code == 503
        assert "等待跨进程写锁超时" in resp.json()["detail"]

    # 锁释放后同一请求恢复正常（任务仍 pending，可批准落沙盒）
    resp = client.post(f"/ingest/{task['id']}/approve")
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"


def _call_tool(srv, tool: str, arguments: dict | None = None):
    async def runner():
        async with Client(srv) as cli:
            return await cli.call_tool(tool, arguments or {})

    result = asyncio.run(runner())
    text = result.content[0].text if result.content else ""
    return result.is_error, text


def test_mcp_write_tools_report_lock_timeout(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_LOCK_TIMEOUT", "0.2")
    srv = create_server(write=True)
    with held_lock():
        is_error, text = _call_tool(srv, "feed_memory", {"text": "本地端口是 8080"})
        assert is_error is True
        assert "等待跨进程写锁超时" in text
        is_error, text = _call_tool(srv, "dream_preview", {})
        assert is_error is True
        assert "等待跨进程写锁超时" in text


def test_cli_approve_reports_lock_timeout(monkeypatch):
    task = ingest.create_ingest(text="CLI 跨进程锁测试：本地端口是 8080", vault=api.get_vault_dir())
    env = {**os.environ, "MEMLAYERS_LOCK_TIMEOUT": "0.3", "PYTHONIOENCODING": "utf-8"}
    with held_lock():
        proc = subprocess.run(
            [sys.executable, "-m", "backend.ingest_cli", "approve", task["id"]],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    assert proc.returncode == 1
    assert "等待跨进程写锁超时" in proc.stderr
    assert "错误" in proc.stderr
    assert ingest.load_task(task["id"])["status"] == "pending"


def test_reentrant_nested_lock_and_release_after_error(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_LOCK_TIMEOUT", "0.3")
    with write_lock():
        with write_lock():
            with write_lock():
                pass
        with pytest.raises(RuntimeError):
            with write_lock():
                raise RuntimeError("boom")
    # 异常后锁正常释放：另一进程能立刻拿到（不等待超时）
    proc, lines = _spawn_child(0.1)
    try:
        _wait_locked(proc, lines, timeout=10)
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=10)
