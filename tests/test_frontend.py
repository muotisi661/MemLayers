"""M4 段1 前端测试：静态托管可达、页面关键锚点与离线性。

只做段1口径：页面由 FastAPI 静态托管，数据走 /layers 与 /memories。
"""

from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import app

client = TestClient(app)
FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "index.html"


def test_index_served_at_root():
    """GET / 返回 200 HTML，且与 frontend/index.html 逐字节一致。"""
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert r.text == FRONTEND_INDEX.read_text(encoding="utf-8")


def test_index_contains_key_anchors():
    """页面含关键锚点：品牌、沙盒状态行、hero、四层玻璃板、条目表、详情。"""
    html = client.get("/").text
    for anchor in ("brand", "sandbox-status", "hero", "layers", "memories", "detail"):
        assert f'data-anchor="{anchor}"' in html
    for layer in ("L0", "L1", "L2", "L3"):
        assert f'data-layer="{layer}"' in html


def test_index_wires_api_and_visual_tokens():
    """页面调用 /layers、/memories，并带液态玻璃/四层配色/保鲜点关键样式。"""
    html = client.get("/").text
    assert "'/layers'" in html or '"/layers"' in html
    assert "'/memories'" in html or '"/memories"' in html
    assert "/memories/" in html
    # 黑曜石底 + 四层发光色 + 磨砂模糊 + 四档保鲜点
    assert "#0a0b0d" in html
    assert "backdrop-filter" in html
    for token in ("--l0", "--l1", "--l2", "--l3", "dot fresh", "dot aging", "dot stale", "dot missing"):
        assert token in html


def test_index_has_no_external_resources():
    """不依赖外网 CDN：无外链 script/link 与常见 CDN 域名。"""
    html = client.get("/").text.lower()
    for bad in ("cdn.", "googleapis", "gstatic", "unpkg", "jsdelivr", "cdnjs"):
        assert bad not in html
    assert "<script src=" not in html
    assert "<link " not in html


def test_api_routes_still_reachable_with_static_mount():
    """静态挂载在根路径后，既有 API 路由不被吞掉。"""
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/layers").status_code == 200
    assert client.get("/memories").status_code == 200
