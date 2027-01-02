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


def test_index_has_timeline_slider_and_freshness_counts():
    """段2：保鲜时间轴滑杆（-30~+180 天）、/freshness?at= 现算与四档计数锚点。"""
    html = client.get("/").text
    assert 'data-anchor="timeline"' in html
    assert 'data-anchor="freshness-counts"' in html
    assert 'id="day-slider"' in html
    assert 'type="range"' in html
    assert 'min="-30"' in html
    assert 'max="180"' in html
    # 时间轴调 /freshness?at=YYYY-MM-DD 现算
    assert "/freshness?at=" in html
    for key in ("fresh", "aging", "stale", "missing"):
        assert f'id="count-{key}"' in html


def test_index_has_layer_filter_controls():
    """段2：按层筛选控件：四层玻璃板可点选（role/aria-pressed）+「全部」恢复按钮。"""
    html = client.get("/").text
    assert 'data-anchor="layer-filter"' in html
    assert 'data-filter="all"' in html
    assert 'id="filter-clear"' in html
    for key in ("L0", "L1", "L2", "L3"):
        assert f'data-layer="{key}" role="button"' in html
    # 4 层玻璃板 + 全部按钮均带 aria-pressed，选中态用 selected 样式
    assert html.count('aria-pressed=') >= 5
    assert "layer-card.selected" in html


def test_index_has_feed_controls_and_examples():
    """段3：投喂区锚点、四类示例按钮与输入框/判定/写入/重置控件。"""
    html = client.get("/").text
    assert 'data-anchor="feed"' in html
    assert 'data-anchor="feed-input"' in html
    assert 'id="feed-input"' in html
    assert 'id="feed-judge"' in html
    assert 'id="feed-apply"' in html
    assert 'id="sandbox-reset"' in html
    assert 'data-anchor="feed-result"' in html
    assert 'id="feed-feedback"' in html
    # 四类示例：易腐 / 约束 / 流程 / 判不了
    for kind in ("perishable", "constraint", "procedure", "unknown"):
        assert f'data-example="{kind}"' in html
    for text in ("本地端口是 8080", "以后一律用中文回复", "升级前先备份再验证", "嗯？"):
        assert text in html


def test_index_wires_feed_and_reset_apis():
    """段3：前端按 M3 契约调 POST /feed（含 apply 字段与 inbox 说明）和 /sandbox/reset。"""
    html = client.get("/").text
    assert "'/feed'" in html or '"/feed"' in html
    assert "'/sandbox/reset'" in html or '"/sandbox/reset"' in html
    assert "apply: false" in html
    assert "apply: true" in html
    # 判不了进 inbox 的说明文案
    assert "inbox" in html
    assert "待归并" in html
    # 写后刷新四层板/条目表/保鲜计数；错误信息不吞
    assert "method: 'POST'" in html
    assert "detail" in html
    assert "loadLayers()" in html
    assert "loadMemories()" in html
    assert "loadFreshness(" in html


def test_index_has_dream_controls_and_empty_state():
    """段4：dream 区锚点：预览归并 / 应用到沙盒 / 结果与反馈容器、无冲突空状态。"""
    html = client.get("/").text
    assert 'data-anchor="dream"' in html
    assert 'id="dream-preview"' in html
    assert 'id="dream-apply"' in html
    assert 'data-anchor="dream-result"' in html
    assert 'id="dream-feedback"' in html
    assert "预览归并" in html
    assert "应用到沙盒" in html
    # 无冲突时的明确空状态文案
    assert "dream-empty" in html
    assert "当前无冲突" in html


def test_index_wires_dream_apis_and_diff_styles():
    """段4：调 /dream/preview 与 /dream/apply，diff 旧句红删线、新句绿、影响文件与 verified 说明。"""
    html = client.get("/").text
    assert "'/dream/preview'" in html or '"/dream/preview"' in html
    assert "'/dream/apply'" in html or '"/dream/apply"' in html
    # diff 样式：旧句红色删除线 / 新句绿色
    assert "diff-del" in html and "line-through" in html
    assert "diff-add" in html
    # 受影响文件 + verified 更新前后说明
    assert "受影响文件" in html
    assert "verified_before" in html and "verified_after" in html
    # 应用后刷新四层板/条目表/保鲜计数，并同步已展开的详情
    assert "refreshData()" in html
    assert "loadDetail(" in html


def test_index_respects_reduced_motion_and_visible_focus():
    """段4 视觉打磨：偏好减少动效时不播过渡动画；按钮/输入框键盘焦点可见。"""
    html = client.get("/").text
    assert "prefers-reduced-motion: reduce" in html
    assert "button:focus-visible" in html
    # 移动端不溢出的防线：窄屏单列 + 长文本可断行
    assert "max-width: 520px" in html
    assert "overflow-wrap: anywhere" in html


def test_index_has_ask_controls_and_examples():
    """M8 段2：问答区锚点：问题输入框、提问/重建索引按钮、结果与反馈容器、三题示例。"""
    html = client.get("/").text
    assert 'data-anchor="ask"' in html
    assert 'data-anchor="ask-input"' in html
    assert 'id="ask-input"' in html
    assert 'id="ask-submit"' in html
    assert 'id="ask-index"' in html
    assert 'data-anchor="ask-result"' in html
    assert 'id="ask-feedback"' in html
    for q in ("本地端口到底是 11434 还是 8080？", "每周记忆整理流程是什么？", "林小满的银行卡号是多少？"):
        assert q in html
    # 三题示例分别标出冲突 / 流程 / 无依据
    for kind in ("冲突", "流程", "无依据"):
        assert kind in html


def test_index_wires_ask_api_and_renders_answer_blocks():
    """M8 段2：前端调 POST /ask 与 /index/rebuild，渲染引用出处/冲突提示/不知道态/mode。"""
    html = client.get("/").text
    assert "postJSON('/ask'" in html
    assert "postJSON('/index/rebuild')" in html
    # 引用出处字段：标题链 + 路径 + layer + freshness + verified + 片段
    for token in ("citations", "title_chain", "layer-badge", "dot ' + esc(fkey)", "verified", "snippet", "ask-cite-path"):
        assert token in html
    # 冲突提示：冲突组 + preferred + 被取代
    assert "conflict.groups" in html
    assert "preferred" in html
    assert "被取代" in html
    # low_confidence 明确「不知道」态
    assert "low_confidence" in html
    assert "不知道" in html
    assert "low_confidence_reason" in html
    # mode 徽标区分 llm / 摘录式，并显示降级原因
    assert "mode: " in html
    assert "extractive" in html and "llm" in html
    assert "degrade_reason" in html
    # 沿用现有令牌弹窗与液态玻璃样式
    assert "authFetch(" in html
    assert "ask-panel" in html
    # 引用路径点击可展开条目详情
    assert "openDetail(id)" in html


def test_index_has_review_section_and_card_anchors():
    """M15：摄入待审区锚点（刷新/列表/空态/反馈）；卡片要素：标题、要点、来源、mode 徽标、相似与冲突、阶段耗时。"""
    html = client.get("/").text
    assert 'data-anchor="review"' in html
    assert 'id="review-refresh"' in html
    assert 'id="review-list"' in html
    assert 'id="review-empty"' in html
    assert 'id="review-feedback"' in html
    assert "暂无待审任务" in html
    # 确认（approve）/丢弃（discard）按钮文案
    assert "确认入库" in html
    assert "丢弃" in html
    for token in (
        "review-title",
        "review-points",
        "review-source",
        "review-mode",
        "review-flag similar",
        "review-flag conflict",
        "阶段耗时",
        "mode: extractive 摘录式",
        "mode: llm 生成",
    ):
        assert token in html, token


def test_index_wires_review_apis_and_failed_cards():
    """M15：待审区调 GET /ingest 与逐条详情；approve/discard 走现有 API 与 authFetch；空态与 failed 卡片可见。"""
    html = client.get("/").text
    assert "getJSON('/ingest')" in html
    assert "'/ingest/' + encodeURIComponent(t.id)" in html
    assert "postJSON('/ingest/' + encodeURIComponent(id) + '/approve')" in html
    assert "postJSON('/ingest/' + encodeURIComponent(id) + '/discard')" in html
    assert "authFetch(" in html
    # 空态展示与 approve 后刷新条目表/四层板
    assert "renderReview([])" in html
    assert "loadReview()" in html
    assert "refreshData()" in html
    # failed 任务卡片：错误码 + 阶段 + 降级提示（hint），不隐藏失败任务
    assert "review-card failed" in html
    assert "错误码" in html
    assert "降级提示" in html
    assert "err.code" in html and "err.stage" in html and "err.hint" in html
    assert "t.status === 'failed'" in html


def test_index_polls_running_review_tasks_and_auto_refreshes():
    """异步摄入：待审区渲染 running 卡片（当前阶段 + 已用耗时），定时轮询并在完成后自动刷新。"""
    html = client.get("/").text
    assert "REVIEW_POLL_MS" in html
    assert "scheduleReviewPoll" in html
    assert "reviewRunningCard" in html
    assert "review-card running" in html
    assert "data-status=\"running\"" in html
    assert "current_stage" in html
    assert "elapsed_ms" in html
    assert "t.status === 'running'" in html
    assert "后台任务完成" in html
    assert "setTimeout" in html
    # 轮询覆盖 running：待审列表过滤 running，卡片渲染分派 running（无确认/丢弃按钮）
    assert "t.status === 'failed' || t.status === 'running'" in html
    assert "if (t.status === 'running') return reviewRunningCard(t)" in html
    running_fn = html.split("function reviewRunningCard(t)", 1)[1].split("function reviewFailedCard(t)", 1)[0]
    assert "确认入库" not in running_fn and "data-action" not in running_fn
    assert "自动轮询" in running_fn


def test_review_mobile_no_overflow_rules():
    """M15：待审区 390px 不溢出防线：窄屏面板 padding、卡片单列头部、按钮平分、长文本断行。"""
    html = client.get("/").text
    assert ".review-card-actions .btn" in html
    assert "flex: 1 1 auto" in html
    assert ".review-title" in html and "overflow-wrap: anywhere" in html
    assert ".review-source" in html and "word-break: break-all" in html
    block = html.split("@media (max-width: 520px)", 1)[1].split("</style>", 1)[0]
    assert ".review-panel" in block
    assert ".review-card-actions .btn" in block
    assert ".review-card-head { flex-direction: column" in block
