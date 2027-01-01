"""发布前校验：版本号出处一致（pyproject / 后端常量 / FastAPI / MCP server / 落地页）。"""

import tomllib
from pathlib import Path

from backend import __version__, app as app_module
from backend.mcp_server import VERSION as MCP_VERSION
from backend.mcp_server import server as mcp_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_version_single_source():
    """pyproject 与 backend.__version__ 一致。"""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == __version__


def test_version_matches_runtime():
    """FastAPI app.version 与 MCP server 版本都来自同一常量。"""
    assert app_module.app.version == __version__
    assert MCP_VERSION == __version__
    assert mcp_server.name == "memlayers"


def test_version_in_docs_and_changelog():
    """落地页与 CHANGELOG 已同步当前版本号。"""
    landing = (REPO_ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert f"v{__version__}" in landing
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## v{__version__}" in changelog


def test_no_stale_previous_version_strings():
    """上一版版本号不应残留在代码与文档里（CHANGELOG 历史条目除外）。"""
    version = __version__
    major, minor, patch = (int(part) for part in version.split("."))
    previous = f"{major}.{minor}.{patch - 1}"
    targets = [
        "pyproject.toml",
        "backend/app.py",
        "backend/mcp_server.py",
        "README.md",
        "docs/index.html",
    ]
    for rel in targets:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert previous not in text, f"{rel} 仍含旧版本号 {previous}"
