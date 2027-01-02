"""异步摄入（执行段3）测试：媒体后台线程状态机、进度轮询、失败留档、重启标记、前端/MCP/CLI 关键路径。

覆盖：
- POST /ingest 媒体档立即返回（execution=async、status=running、current_stage），不阻塞在下载/转写；
  后台线程跑下载→抽音频→转录→提炼→预检，stages 实时更新（running 占位 → done/failed），
  GET /ingest/{id} 轮询到 current_stage/elapsed_ms，完成后自动转 pending（待审）；
- 失败留档：后台 MediaError → status=failed + error(stage/code/message/hint) + 失败阶段，
  approve/discard 在 running 与 failed 时都 409，不伪造待审；
- 进程重启标记：running 且 worker 已不在（死 pid / 同进程无活跃线程）→ GET /ingest/{id} 与
  recover_stale_tasks()、lifespan 启动都标 failed（error.code=interrupted），不假装还在跑；
  真正在跑的任务不会被误标；
- 文本/网页档保持同步（execution=sync，直接 pending），与媒体档行为差异明确；
- MCP ingest_url：媒体链接立即返回任务 id 与 poll 轮询提示（list_pending 不含 running），
  网页链接仍同步 pending；CLI add 媒体任务默认返回 running、--wait 等完成；
- 前端待审区：running 卡片 + 定时轮询（stage+耗时）+ 完成后自动刷新（test_frontend.py 补充断言）。
"""

import asyncio
import hashlib
import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp.client import Client

from backend import embedding, ingest, media
from backend.app import app
from backend.ingest_cli import main as cli_main
from backend.mcp_server import create_server
from backend.tokenize import tokenize

client = TestClient(app)

LLM_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
    "MEMLAYERS_TOKEN",
    "MEMLAYERS_INGEST_DIR",
    "MEMLAYERS_INGEST_TIMEOUT",
    "MEMLAYERS_INGEST_INBOX",
    "MEMLAYERS_MCP_WRITE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class HashEmbedder:
    """确定性 512 维词袋假 embedding（与其它测试同口径），避免触发模型下载。"""

    model_name = "fake/hash-bge-512"
    dim = 512

    def embed(self, texts):
        out = []
        for text in texts:
            vec = [0.0] * self.dim
            for tok in tokenize(text):
                idx = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:8], 16) % self.dim
                vec[idx] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def _ingest_dir() -> Path:
    return _sandbox().parent / "ingest"


def _wait_task(task_id: str, timeout: float = 8.0) -> dict:
    """轮询 GET /ingest/{id} 直到离开 running。"""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/ingest/{task_id}").json()
        if last.get("status") != "running":
            return last
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 在 {timeout}s 内未完成：{last}")


def _wait_until(predicate, timeout: float = 5.0, what: str = "条件"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"等待超时：{what}")


def _fake_extractor():
    calls: list = []

    def extract(src: Path, out_wav: Path) -> dict:
        calls.append(Path(src).name)
        out_wav = Path(out_wav)
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        out_wav.write_bytes(b"RIFFfake-wav")
        return {
            "path": out_wav,
            "sample_rate": 16000,
            "channels": 1,
            "size_bytes": out_wav.stat().st_size,
            "extract_s": 0.01,
        }

    extract.calls = calls
    return extract


def _fake_transcriber(*, text: str = "本地模型服务端口改为 9999，客户端要同步更新连接地址。"):
    def transcribe(wav_path: Path, params: dict):
        return (
            [{"start": 0.0, "end": 2.0, "text": text}],
            {"language": "zh", "language_probability": 0.95, "audio_duration_s": 2.0},
        )

    return transcribe


def _gated_downloader(started, release, *, fail: media.MediaError | None = None):
    def download(url: str, dest_dir: Path) -> dict:
        started.set()
        assert release.wait(8), "测试门控未释放"
        if fail is not None:
            raise fail
        dest = Path(dest_dir) / "source.m4a"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-media-bytes")
        return {
            "path": dest,
            "title": "门控测试音频",
            "duration_s": 5.0,
            "extractor": "FakeExtractor",
            "webpage_url": url,
            "filesize_bytes": dest.stat().st_size,
        }

    return download


def _gated_transcriber(started, release):
    def transcribe(wav_path: Path, params: dict):
        started.set()
        assert release.wait(8), "测试门控未释放"
        return (
            [{"start": 0.0, "end": 2.0, "text": "本地模型服务端口改为 9999，客户端要同步更新连接地址。"}],
            {"language": "zh", "language_probability": 0.95, "audio_duration_s": 2.0},
        )

    return transcribe


def _orphan_task(task_id: str, *, worker_pid: int, stage: str = "transcribe") -> dict:
    """构造一条 running 任务 JSON（模拟进程重启前遗留），默认当前阶段 transcribe。"""
    created = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(timespec="seconds")
    task = {
        "id": task_id,
        "status": "running",
        "execution": "async",
        "current_stage": stage,
        "worker_pid": worker_pid,
        "created_at": created,
        "updated_at": created,
        "title": None,
        "source": {"type": "media", "url": "https://example.com/a.mp4", "media_file": None},
        "input": {"title": None, "source_chars": 0, "source_excerpt": ""},
        "media": None,
        "stages": [
            {"name": "download", "status": "done", "duration_ms": 10, "detail": "ok"},
            {"name": "audio_extract", "status": "done", "duration_ms": 20, "detail": "ok"},
            {"name": stage, "status": "running", "duration_ms": None, "detail": None},
        ],
        "error": None,
        "duration_ms": None,
        "draft": None,
        "precheck": None,
        "approval": None,
        "discard": None,
    }
    ingest.save_task(task)
    return task


# ---------- 1. 异步状态流转：立即返回 + 阶段实时更新 + 轮询到 pending ----------


def test_media_ingest_returns_running_immediately_and_updates_stages_live(monkeypatch):
    dl_started, dl_release = threading.Event(), threading.Event()
    tr_started, tr_release = threading.Event(), threading.Event()
    monkeypatch.setattr(media, "default_downloader", _gated_downloader(dl_started, dl_release))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(media, "default_transcriber", _gated_transcriber(tr_started, tr_release))

    t0 = time.monotonic()
    r = client.post("/ingest", json={"url": "https://www.douyin.com/video/7000000000000000002"})
    elapsed = time.monotonic() - t0
    assert r.status_code == 200, r.text
    assert elapsed < 1.0, f"POST /ingest 应立即返回，实际 {elapsed:.2f}s"
    task = r.json()
    assert task["status"] == "running"
    assert task["execution"] == "async"
    assert task["current_stage"] == "download"
    assert task["stages"][-1] == {
        "name": "download",
        "status": "running",
        "duration_ms": None,
        "detail": None,
    }
    assert task["draft"] is None and task["precheck"] is None
    assert isinstance(task["worker_pid"], int) and task["worker_pid"] > 0
    task_id = task["id"]

    # 下载被门控挡住：轮询可见 running + 当前阶段 + 实时 elapsed_ms
    assert dl_started.wait(5)
    polled = _wait_until(lambda: _is_running_stage(task_id, "download", "running"), what="download running")
    assert polled["status"] == "running" and polled["execution"] == "async"
    assert polled["current_stage"] == "download"
    assert isinstance(polled.get("elapsed_ms"), int) and polled["elapsed_ms"] >= 0
    assert client.get("/ingest", params={"status": "running"}).json()["count"] == 1

    # 放行下载 → 抽音频 done → 转录 running（再次门控）
    dl_release.set()
    assert tr_started.wait(5)
    polled2 = _wait_until(lambda: _is_running_stage(task_id, "transcribe", "running"), what="transcribe running")
    assert polled2["current_stage"] == "transcribe"
    by_name = {s["name"]: s for s in polled2["stages"]}
    assert by_name["download"]["status"] == "done"
    assert isinstance(by_name["download"]["duration_ms"], int)
    assert by_name["audio_extract"]["status"] == "done"
    assert by_name["transcribe"]["status"] == "running"
    assert polled2.get("draft") is None

    # 放行转录 → 后台完成提炼/预检 → pending（待审）
    tr_release.set()
    done = _wait_task(task_id)
    assert done["status"] == "pending", done.get("error")
    assert done["execution"] == "async"
    assert done["current_stage"] is None
    names = [s["name"] for s in done["stages"]]
    assert names == ["download", "audio_extract", "transcribe", "refine", "precheck"]
    assert all(s["status"] == "done" for s in done["stages"])
    assert all(isinstance(s["duration_ms"], int) and s["duration_ms"] >= 0 for s in done["stages"])
    assert isinstance(done["duration_ms"], int)
    assert done["draft"]["mode"] == "extractive"
    assert done["precheck"]["ran"] is True
    assert client.get("/ingest", params={"status": "running"}).json()["count"] == 0
    assert client.get("/ingest", params={"status": "pending"}).json()["count"] == 1


def _is_running_stage(task_id: str, stage: str, status: str):
    detail = client.get(f"/ingest/{task_id}").json()
    if detail.get("status") != "running" or detail.get("current_stage") != stage:
        return None
    for item in detail.get("stages") or []:
        if item.get("name") == stage and item.get("status") == status:
            return detail
    return None


# ---------- 2. 失败留档 + 状态机（running 不允许 approve/discard） ----------


def test_async_failure_keeps_failed_task_and_blocks_review_actions(monkeypatch):
    started, release = threading.Event(), threading.Event()
    boom = media.MediaError(
        "音视频下载失败：站点要求登录态/新鲜 Cookie（反爬或登录墙），本工具不做反爬对抗",
        stage="download",
        code="cookies_required",
        status_code=422,
    )
    monkeypatch.setattr(media, "default_downloader", _gated_downloader(started, release, fail=boom))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())

    r = client.post("/ingest", json={"url": "https://v.douyin.com/abc/"})
    assert r.status_code == 200, r.text
    task_id = r.json()["id"]
    assert started.wait(5)

    # running 期间不能 approve/discard（不伪造可审状态）
    a = client.post(f"/ingest/{task_id}/approve")
    assert a.status_code == 409 and "running" in a.json()["detail"]
    d = client.post(f"/ingest/{task_id}/discard")
    assert d.status_code == 409 and "running" in d.json()["detail"]
    assert client.get(f"/ingest/{task_id}").json()["status"] == "running"

    release.set()
    failed = _wait_task(task_id)
    assert failed["status"] == "failed"
    assert failed["error"]["stage"] == "download"
    assert failed["error"]["code"] == "cookies_required"
    assert "text 模式" in failed["error"]["hint"] and "media_file" in failed["error"]["hint"]
    assert failed["stages"][0]["name"] == "download"
    assert failed["stages"][0]["status"] == "failed"
    assert failed["draft"] is None and failed["precheck"] is None
    assert failed["current_stage"] is None

    # 磁盘留档一致（重读文件）
    on_disk = json.loads((_ingest_dir() / f"{task_id}.json").read_text(encoding="utf-8"))
    assert on_disk["status"] == "failed" and on_disk["error"]["code"] == "cookies_required"

    listed = client.get("/ingest", params={"status": "failed"}).json()
    assert listed["count"] == 1 and listed["items"][0]["id"] == task_id
    assert listed["items"][0]["error_stage"] == "download"
    assert client.get("/ingest", params={"status": "pending"}).json()["count"] == 0
    assert client.post(f"/ingest/{task_id}/approve").status_code == 409
    assert client.post(f"/ingest/{task_id}/discard").status_code == 409


# ---------- 3. 进程重启：running 任务标 failed（interrupted），不假装在跑 ----------


def test_stale_running_task_marked_failed_on_read_and_recover(monkeypatch):
    dead_pid = 987654321  # 不存在的进程号（跨平台都不会误判为存活）
    tid_read = "ing-aaaaaaaaaaaa"
    _orphan_task(tid_read, worker_pid=dead_pid)

    detail = client.get(f"/ingest/{tid_read}").json()
    assert detail["status"] == "failed"
    assert detail["current_stage"] is None
    assert detail["error"]["code"] == "interrupted"
    assert detail["error"]["stage"] == "transcribe"
    assert detail["error"]["recovered"] is True
    assert "不假装" in detail["error"]["message"]
    assert detail["stages"][-1]["name"] == "transcribe"
    assert detail["stages"][-1]["status"] == "failed"
    assert detail["stages"][-1]["detail"]
    assert isinstance(detail["duration_ms"], int) and detail["duration_ms"] >= 0
    # 落盘生效：不再假装 running
    on_disk = json.loads((_ingest_dir() / f"{tid_read}.json").read_text(encoding="utf-8"))
    assert on_disk["status"] == "failed" and on_disk["error"]["code"] == "interrupted"
    assert client.get("/ingest", params={"status": "running"}).json()["count"] == 0
    assert client.get("/ingest", params={"status": "failed"}).json()["count"] == 1

    # 同 pid 但本进程没有对应线程（线程丢失/重启后复用 pid）也要标 failed
    tid_same = "ing-bbbbbbbbbbbb"
    _orphan_task(tid_same, worker_pid=os.getpid(), stage="download")
    recovered = ingest.recover_stale_tasks()
    ids = {t["id"] for t in recovered}
    assert tid_same in ids
    again = client.get(f"/ingest/{tid_same}").json()
    assert again["status"] == "failed" and again["error"]["stage"] == "download"
    assert again["error"]["code"] == "interrupted"


def test_live_running_task_is_not_recovered_and_lifespan_recovers_orphans(monkeypatch):
    started, release = threading.Event(), threading.Event()
    monkeypatch.setattr(media, "default_downloader", _gated_downloader(started, release))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(media, "default_transcriber", _fake_transcriber())

    r = client.post("/ingest", json={"url": "https://example.com/live.mp4"})
    assert r.status_code == 200, r.text
    live_id = r.json()["id"]
    assert started.wait(5)

    # 活着的任务不会被 recover_stale_tasks / GET 误标 failed
    assert all(t["id"] != live_id for t in ingest.recover_stale_tasks())
    assert client.get(f"/ingest/{live_id}").json()["status"] == "running"

    # lifespan 启动：遗留 running 孤儿任务标 failed，活任务不受影响
    tid_orphan = "ing-cccccccccccc"
    _orphan_task(tid_orphan, worker_pid=987654321)
    with TestClient(app) as c:
        status = c.get(f"/ingest/{tid_orphan}").json()
        assert status["status"] == "failed" and status["error"]["code"] == "interrupted"
        assert c.get(f"/ingest/{live_id}").json()["status"] == "running"

    release.set()
    done = _wait_task(live_id)
    assert done["status"] == "pending", done.get("error")


# ---------- 4. 文本/网页档保持同步，行为差异明确 ----------


def test_text_and_web_ingest_stay_sync(monkeypatch):
    r = client.post("/ingest", json={"text": "本地模型服务端口改为 9999，客户端同步更新连接地址。"})
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["status"] == "pending" and task["execution"] == "sync"
    assert task["current_stage"] is None
    assert [s["name"] for s in task["stages"]] == ["refine", "precheck"]
    assert all(s["status"] == "done" for s in task["stages"])
    assert client.get("/ingest", params={"status": "running"}).json()["count"] == 0

    # 网页 url 同步抓取 + 提炼 + 预检
    from backend import ingest as ingest_mod

    monkeypatch.setattr(
        ingest_mod,
        "fetch_url",
        lambda url, **kw: {
            "url": url,
            "final_url": url,
            "content_type": "text/html",
            "title": "示例网页标题",
            "text": "第一段：本地模型服务迁移说明，迁移后客户端需要更新连接地址。",
            "truncated": False,
        },
    )
    r2 = client.post("/ingest", json={"url": "https://example.com/article"})
    assert r2.status_code == 200, r2.text
    web = r2.json()
    assert web["status"] == "pending" and web["execution"] == "sync"
    assert web["current_stage"] is None
    assert [s["name"] for s in web["stages"]] == ["fetch", "refine", "precheck"]
    assert all(s["status"] == "done" for s in web["stages"])


# ---------- 5. MCP ingest_url：媒体立即返回 id + 轮询提示；网页同步 ----------


def _mcp_call(srv, tool: str, arguments: dict | None = None):
    async def runner():
        async with Client(srv) as c:
            return await c.call_tool(tool, arguments or {})

    result = asyncio.run(runner())
    text = result.content[0].text if result.content else ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = text
    return result.is_error, payload


def test_mcp_ingest_url_media_returns_poll_hint_and_web_stays_sync(monkeypatch):
    started, release = threading.Event(), threading.Event()
    monkeypatch.setattr(media, "default_downloader", _gated_downloader(started, release))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(media, "default_transcriber", _fake_transcriber())
    srv = create_server(True)

    is_error, data = _mcp_call(srv, "ingest_url", {"url": "https://www.youtube.com/watch?v=abc"})
    assert is_error is False, data
    assert data["status"] == "running" and data["execution"] == "async"
    assert data["id"].startswith("ing-")
    poll = data["poll"]
    assert poll["task_id"] == data["id"]
    assert poll["status_url"] == f"/ingest/{data['id']}"
    assert poll["interval_ms"] == 2000
    assert "轮询" in poll["hint"] and "current_stage" in poll["hint"]
    assert "list_pending" in poll["hint"]
    # running 不进 list_pending
    is_error, listed = _mcp_call(srv, "list_pending")
    assert is_error is False and listed["count"] == 0

    release.set()
    done = _wait_task(data["id"])
    assert done["status"] == "pending", done.get("error")
    is_error, listed2 = _mcp_call(srv, "list_pending")
    assert is_error is False and listed2["count"] == 1
    assert listed2["items"][0]["id"] == data["id"]

    # 网页链接仍同步 pending，不带 poll 字段
    monkeypatch.setattr(
        ingest,
        "fetch_url",
        lambda url, **kw: {
            "url": url,
            "final_url": url,
            "content_type": "text/html",
            "title": "示例文章",
            "text": "第一段：本地模型服务迁移说明，迁移后客户端需要更新连接地址。",
            "truncated": False,
        },
    )
    is_error, web = _mcp_call(srv, "ingest_url", {"url": "https://example.com/article"})
    assert is_error is False, web
    assert web["status"] == "pending" and web["execution"] == "sync"
    assert "poll" not in web


# ---------- 6. CLI add：媒体任务返回 running，--wait 等完成 ----------


def test_cli_add_media_returns_running_and_wait_flag(monkeypatch, capsys):
    started, release = threading.Event(), threading.Event()
    monkeypatch.setattr(media, "default_downloader", _gated_downloader(started, release))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(media, "default_transcriber", _fake_transcriber())

    rc = cli_main(["add", "https://example.com/demo.mp4"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "状态 running" in out and "当前阶段" in out and "execution=async" in out
    assert "show" in out
    assert started.wait(5)
    release.set()
    _wait_until(
        lambda: client.get("/ingest", params={"status": "pending"}).json()["count"] == 1,
        what="CLI 媒体任务转 pending",
    )

    # --wait：等后台跑完再输出 pending
    started2, release2 = threading.Event(), threading.Event()
    monkeypatch.setattr(media, "default_downloader", _gated_downloader(started2, release2))
    release2.set()  # 立即放行，验证 --wait 正常等待路径
    rc2 = cli_main(["add", "https://example.com/demo2.mp4", "--wait", "--timeout", "8"])
    out2 = capsys.readouterr().out
    assert rc2 == 0, out2
    assert "已建任务" in out2 and "状态 pending" in out2