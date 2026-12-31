"""API Bearer token 鉴权与非 loopback 启动闸门。

覆盖：无 token 时默认开放；设 MEMLAYERS_TOKEN 后无头 401、对头 200、错头 401；
/health 与静态页豁免；非 loopback + 无 token 拒绝启动（闸门函数 + CLI 实测）。
"""

import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import app, check_startup_security, is_loopback_host

REPO_ROOT = Path(__file__).resolve().parent.parent
# 测试用假 token（非真实凭据），只出现在测试夹具里
FAKE_TOKEN = "test-fake-token-not-a-real-secret"
client = TestClient(app)

PROTECTED_GETS = (
    "/layers",
    "/memories",
    "/memories?layer=L1",
    "/memories/kernel/KERNEL.md",
    "/freshness",
    "/sandbox",
)
PROTECTED_POSTS = (
    ("/feed", {"content": "本地端口是 8080"}),
    ("/dream/preview", {}),
    ("/dream/apply", {}),
    ("/sandbox/reset", None),
    ("/index/rebuild", None),
)


def _auth(token: str = FAKE_TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ---------- 默认行为：未设 token 时全部开放 ----------


def test_no_token_keeps_api_open(monkeypatch):
    monkeypatch.delenv("MEMLAYERS_TOKEN", raising=False)
    assert client.get("/layers").status_code == 200
    assert client.get("/memories").status_code == 200
    assert client.post("/feed", json={"content": "本地端口是 8080"}).status_code == 200


def test_blank_token_treated_as_unset(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", "   ")
    assert client.get("/layers").status_code == 200


# ---------- 设 token 后：无头 401 ----------


def test_token_set_rejects_missing_header_get(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    for url in PROTECTED_GETS:
        r = client.get(url)
        assert r.status_code == 401, url
        assert r.headers.get("www-authenticate") == "Bearer"
        assert "detail" in r.json()


def test_token_set_rejects_missing_header_post(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    for url, body in PROTECTED_POSTS:
        kwargs = {} if body is None else {"json": body}
        r = client.post(url, **kwargs)
        assert r.status_code == 401, url


def test_token_set_rejects_missing_header_m6_search(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    r = client.get("/search", params={"q": "端口", "mode": "keyword"})
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "Bearer"


# ---------- 设 token 后：对头 200 ----------


def test_token_set_accepts_valid_header(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    for url in PROTECTED_GETS:
        r = client.get(url, headers=_auth())
        assert r.status_code == 200, url
    r = client.post("/feed", json={"content": "本地端口是 8080"}, headers=_auth())
    assert r.status_code == 200


def test_token_scheme_case_insensitive(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    r = client.get("/layers", headers={"Authorization": f"bearer {FAKE_TOKEN}"})
    assert r.status_code == 200


# ---------- 设 token 后：错头 401 ----------


def test_token_set_rejects_wrong_or_malformed_header(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    bad_headers = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Bearer {FAKE_TOKEN}x"},
        {"Authorization": f"Bearer {FAKE_TOKEN.upper()}"},
        {"Authorization": f"Token {FAKE_TOKEN}"},
        {"Authorization": f"Basic {FAKE_TOKEN}"},
        {"Authorization": FAKE_TOKEN},
        {"X-API-Key": FAKE_TOKEN},
    ]
    for headers in bad_headers:
        r = client.get("/layers", headers=headers)
        assert r.status_code == 401, headers


# ---------- 豁免：/health 与静态页面 ----------


def test_health_and_static_page_exempt_with_token_set(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    assert client.get("/health").status_code == 200
    assert client.get("/health").json() == {"status": "ok"}
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_frontend_reads_token_from_localstorage(monkeypatch):
    """页面本身免鉴权，但 API 调用带 Authorization 头（localStorage 读 token，401 时弹窗填入）。"""
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    html = client.get("/").text
    assert "memlayers_token" in html
    assert "localStorage.getItem" in html
    assert "localStorage.setItem" in html
    assert "Authorization" in html
    assert "Bearer " in html
    assert "res.status === 401" in html


# ---------- 启动闸门 ----------


def test_is_loopback_host():
    for host in ("127.0.0.1", "127.0.0.2", "localhost", "LOCALHOST", "::1", "[::1]", " 127.0.0.1 "):
        assert is_loopback_host(host), host
    for host in ("0.0.0.0", "::", "192.168.1.10", "10.0.0.5", "example.com", "", "127.0.0.1.evil.com"):
        assert not is_loopback_host(host), host


def test_startup_gate_blocks_exposed_without_token():
    for host in ("0.0.0.0", "192.168.1.10", "example.com", "::"):
        msg = check_startup_security(host, "")
        assert msg is not None, host
        assert "MEMLAYERS_TOKEN" in msg
        assert host in msg
    assert check_startup_security("0.0.0.0", "   ") is not None


def test_startup_gate_allows_loopback_or_token():
    assert check_startup_security("127.0.0.1", "") is None
    assert check_startup_security("localhost", "") is None
    assert check_startup_security("::1", "") is None
    assert check_startup_security("0.0.0.0", FAKE_TOKEN) is None
    assert check_startup_security("192.168.1.10", FAKE_TOKEN) is None


def test_startup_gate_reads_env(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_HOST", "0.0.0.0")
    monkeypatch.delenv("MEMLAYERS_TOKEN", raising=False)
    assert check_startup_security() is not None
    monkeypatch.setenv("MEMLAYERS_TOKEN", FAKE_TOKEN)
    assert check_startup_security() is None
    monkeypatch.setenv("MEMLAYERS_HOST", "127.0.0.1")
    monkeypatch.delenv("MEMLAYERS_TOKEN", raising=False)
    assert check_startup_security() is None


def test_cli_refuses_exposed_startup_without_token(tmp_path):
    """CLI 实测：MEMLAYERS_HOST=0.0.0.0 且无 token 时不拉起服务，打印错误并非零退出。"""

    env = dict(os.environ)
    env["MEMLAYERS_HOST"] = "0.0.0.0"
    env["MEMLAYERS_SANDBOX_DIR"] = str(tmp_path / "vault")
    env.pop("MEMLAYERS_TOKEN", None)
    proc = subprocess.run(
        [sys.executable, "-m", "backend.app"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode != 0
    assert "拒绝启动" in proc.stderr
    assert "MEMLAYERS_TOKEN" in proc.stderr
