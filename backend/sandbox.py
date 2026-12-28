"""M3 段3 沙盒副本：写接口只写沙盒，样本原件（源 vault）永不被改写。

环境变量：
- MEMLAYERS_VAULT：源 vault 路径，默认仓库内 sample-vault
- MEMLAYERS_SANDBOX_DIR：沙盒目录，默认仓库内 .sandbox/vault（已 .gitignore）

只读接口（/layers、/memories、/freshness）统一读沙盒；POST /sandbox/reset 后
沙盒即源的逐文件副本。源与沙盒指向同一目录（或互相嵌套）时直接拒绝，防止误删源。
"""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = _REPO_ROOT / "sample-vault"
DEFAULT_SANDBOX = _REPO_ROOT / ".sandbox" / "vault"

# 记录沙盒当前对应的源路径，源变化时自动重新复制
_SOURCE_MARKER = ".memlayers-source"
_LOCK = threading.RLock()


class SandboxError(RuntimeError):
    """沙盒路径配置非法（与源相同或互相嵌套）。"""


def source_dir() -> Path:
    """源 vault：每次现读环境变量，方便测试覆盖。"""
    raw = os.environ.get("MEMLAYERS_VAULT")
    return Path(raw).expanduser() if raw else DEFAULT_SOURCE


def sandbox_dir() -> Path:
    """沙盒目录：每次现读环境变量。"""
    raw = os.environ.get("MEMLAYERS_SANDBOX_DIR")
    return Path(raw).expanduser() if raw else DEFAULT_SANDBOX


def _check_layout(src: Path, dst: Path) -> None:
    """源与沙盒不能相同或互相嵌套，否则 reset 会删到源。"""
    src_r, dst_r = src.resolve(), dst.resolve()
    if src_r == dst_r or src_r in dst_r.parents or dst_r in src_r.parents:
        raise SandboxError(f"沙盒目录不能与源 vault 相同或嵌套：{dst}")


def _copy_source(src: Path, dst: Path) -> None:
    """把源逐项复制到沙盒（覆盖式重建），并记录源路径。"""
    src_r, dst_r = src.resolve(), dst.resolve()
    _check_layout(src_r, dst_r)
    if dst_r.exists():
        shutil.rmtree(dst_r)
    dst_r.mkdir(parents=True, exist_ok=True)
    if src_r.is_dir():
        for item in src_r.iterdir():
            target = dst_r / item.name
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            else:
                shutil.copy2(item, target)
    (dst_r / _SOURCE_MARKER).write_text(str(src_r), encoding="utf-8")


def _marker_matches(src: Path, dst: Path) -> bool:
    marker = dst / _SOURCE_MARKER
    if not marker.is_file():
        return False
    try:
        return marker.read_text(encoding="utf-8").strip() == str(src.resolve())
    except OSError:
        return False


def _is_blank(dst: Path) -> bool:
    """沙盒目录除源标记外没有任何文件（视为未初始化）。"""
    try:
        return all(p.name == _SOURCE_MARKER for p in dst.iterdir())
    except OSError:
        return True


def ensure_sandbox() -> Path:
    """确保沙盒存在且与当前源一致：缺失、空白或源变化时复制源。"""
    src, dst = source_dir(), sandbox_dir()
    with _LOCK:
        _check_layout(src, dst)
        if not dst.is_dir() or not _marker_matches(src, dst) or _is_blank(dst):
            _copy_source(src, dst)
    return dst


def reset_sandbox() -> Path:
    """一键恢复：清空沙盒后从源重新复制，结果与源逐文件一致。"""
    src, dst = source_dir(), sandbox_dir()
    with _LOCK:
        _copy_source(src, dst)
    return dst
