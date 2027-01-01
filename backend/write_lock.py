"""M12 写路径共享锁：REST 与 MCP 的所有写路径共用同一把进程内锁。

使用方：
- POST /feed（apply=true 写入）与 MCP feed_memory → 走 app.run_feed
- POST /dream/apply → 走 app.run_dream_apply（含 apply 前冲突重检）
- 只读的 /dream/preview 与 MCP dream_preview 也持锁，避免读到半写状态

用 threading.RLock（可重入）：同一线程内嵌套调用（如 run_feed 内部再进锁）
不会自锁；跨线程/跨请求严格串行，保证「读状态 → 判定 → 写盘」整段互斥。
锁只有这一份实现，禁止在调用方各复制一把。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from collections.abc import Iterator

WRITE_LOCK = threading.RLock()


@contextmanager
def write_lock() -> Iterator[None]:
    """持有全局写锁（可重入）的上下文管理器。"""
    with WRITE_LOCK:
        yield
