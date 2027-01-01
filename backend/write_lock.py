"""M12/优化段3 写路径共享锁：进程内 RLock + 跨进程文件锁。

使用方（三入口全部经由 write_lock()）：
- REST：POST /feed、POST /dream/preview、POST /dream/apply、POST /ingest/{id}/approve|discard
- MCP：feed_memory / dream_preview / dream_apply（与 REST 同函数同锁）
- CLI：python -m backend.ingest_cli approve|discard（复用 app.approve_ingest / discard_ingest）

两层锁：
1. 进程内 threading.RLock（保留，可重入）：同一线程内嵌套调用（如 approve 内再走 run_feed）
   不会自锁；跨线程/跨请求严格串行。
2. 跨进程文件锁：锁文件默认在沙盒目录同级（.sandbox/.memlayers-write.lock，
   MEMLAYERS_LOCK_FILE 可覆盖），Windows 用 msvcrt.locking、POSIX 用 fcntl.flock，
   非阻塞抢锁 + 短间隔重试；超过 MEMLAYERS_LOCK_TIMEOUT（默认 10 秒，可传参覆盖）
   抛 LockTimeoutError，明确报错不死等。锁文件放在沙盒 vault 之外，POST /sandbox/reset
   重建沙盒目录时不会删到正在使用的锁文件。

锁只有这一份实现，禁止在调用方各复制一把。
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .sandbox import sandbox_dir

WRITE_LOCK = threading.RLock()
DEFAULT_TIMEOUT = 10.0
LOCK_FILE_ENV = "MEMLAYERS_LOCK_FILE"
LOCK_TIMEOUT_ENV = "MEMLAYERS_LOCK_TIMEOUT"
_POLL_INTERVAL = 0.05

_state = threading.local()


class LockTimeoutError(TimeoutError):
    """等待跨进程写锁超时（另一个 MemLayers 进程正在写同一沙盒）。"""


def lock_file_path() -> Path:
    """跨进程写锁文件：默认沙盒目录同级的 .memlayers-write.lock。"""
    raw = os.environ.get(LOCK_FILE_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return sandbox_dir().parent / ".memlayers-write.lock"


def _resolve_timeout(timeout: float | None) -> float:
    """超时秒数：显式参数优先，其次 MEMLAYERS_LOCK_TIMEOUT，非法/未设回落默认值。"""
    if timeout is not None:
        return max(0.0, float(timeout))
    raw = os.environ.get(LOCK_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_TIMEOUT
    return DEFAULT_TIMEOUT


def _try_lock(fh) -> None:
    """非阻塞尝试独占锁；已被占用时抛 OSError（Windows/POSIX 各自实现）。"""
    if os.name == "nt":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fh) -> None:
    """释放独占锁并关闭文件句柄。"""
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _acquire_file_lock(path: Path, timeout: float):
    """抢跨进程文件锁：超时抛 LockTimeoutError（带锁文件路径与等待秒数）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    fh = os.fdopen(fd, "r+b")
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"\0")
            fh.flush()
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    while True:
        try:
            _try_lock(fh)
            return fh
        except OSError:
            if time.monotonic() >= deadline:
                fh.close()
                raise LockTimeoutError(
                    f"等待跨进程写锁超时（{timeout:g} 秒）：{path} 正被另一个 MemLayers 进程占用；"
                    "请等对方完成写入后重试，或调大 MEMLAYERS_LOCK_TIMEOUT"
                ) from None
            time.sleep(_POLL_INTERVAL)


@contextmanager
def write_lock(timeout: float | None = None) -> Iterator[None]:
    """持有全局写锁（进程内可重入 + 跨进程文件锁）的上下文管理器。

    timeout 仅在最外层（本线程首次进入）生效；嵌套调用复用外层已持有的文件锁。
    """
    with WRITE_LOCK:
        depth = getattr(_state, "depth", 0)
        if depth > 0:
            _state.depth = depth + 1
            try:
                yield
            finally:
                _state.depth -= 1
            return
        fh = _acquire_file_lock(lock_file_path(), _resolve_timeout(timeout))
        _state.depth = 1
        try:
            yield
        finally:
            _state.depth = 0
            _unlock(fh)
