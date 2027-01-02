"""M14 音视频段测试：yt-dlp 下载 + 本地 ASR 转录 + 降级三档（全部用合成 fixture / mock，不联网）。

覆盖：
- 音视频 URL 识别（媒体后缀/视频站点），以及网页响应 audio/* 时转媒体流水线；
- 媒体全链（下载→抽音频→ASR 带时间戳→提炼→预检→待审）用注入替身跑通：
  POST /ingest 立即返回 running（execution=async、current_stage），GET /ingest/{id} 轮询到 pending；
  任务 stages 如实记录每阶段状态与耗时、媒体/转录产物只落沙盒 ingest 目录、
  默认不落盘记忆库、approve 才写沙盒、源 vault 零改动；
- 降级三档：下载失败（反爬/登录态/链接失效）→ failed 任务带明确错误 + 手动投喂提示（text/media_file）+
  可查；ASR 失败 → failed 任务 + 设备提示；缺可选依赖 → 明确安装提示；
- media_file 本地投喂（inbox 纯文件名、后缀校验、防路径穿越）；
- 转录时间戳格式、素材截断、空转录失败、ASR 环境变量档位透传；
- 真实 ffmpeg 抽音频（有 ffmpeg 时执行，合成 wav 素材由标准库生成）。
"""

import hashlib
import json
import math
import os
import re
import shutil
import threading
import time
import wave
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import embedding, ingest, media
from backend.app import app
from backend.tokenize import tokenize

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
FAKE_LLM_KEY = "test-fake-key-not-a-real-secret"
client = TestClient(app)

CLEAN_ENV_KEYS = (
    "MEMLAYERS_LLM_BASE_URL",
    "MEMLAYERS_LLM_MODEL",
    "MEMLAYERS_LLM_API_KEY",
    "MEMLAYERS_LLM_TIMEOUT",
    "MEMLAYERS_TOKEN",
    "MEMLAYERS_INGEST_DIR",
    "MEMLAYERS_INGEST_TIMEOUT",
    "MEMLAYERS_INGEST_INBOX",
    "MEMLAYERS_ASR_MODEL",
    "MEMLAYERS_ASR_REVISION",
    "MEMLAYERS_ASR_DEVICE",
    "MEMLAYERS_ASR_COMPUTE_TYPE",
    "MEMLAYERS_ASR_LANGUAGE",
    "MEMLAYERS_ASR_CPU_THREADS",
    "MEMLAYERS_ASR_DOWNLOAD_ROOT",
    "MEMLAYERS_FFMPEG",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

TS_LINE_RE = re.compile(r"^\[\d{2}:\d{2}\.\d -> \d{2}:\d{2}\.\d\] .+$")

FAKE_SEGMENTS = [
    {"start": 0.0, "end": 2.4, "text": "今天讲本地模型服务端口迁移"},
    {"start": 2.4, "end": 7.5, "text": "把旧的 8080 改到 9999"},
    {"start": 7.5, "end": 11.0, "text": "客户端要同步更新连接地址"},
]


class HashEmbedder:
    """确定性 512 维词袋假 embedding（与 test_ingest.py 同口径），避免测试触发模型下载。"""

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
    for key in CLEAN_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(embedding, "make_embedder", lambda: HashEmbedder())


def _sandbox() -> Path:
    return Path(os.environ["MEMLAYERS_SANDBOX_DIR"])


def _ingest_dir() -> Path:
    return _sandbox().parent / "ingest"


def _wait_task(task_id: str, timeout: float = 5.0) -> dict:
    """轮询 GET /ingest/{id} 直到后台任务离开 running（异步摄入契约）。"""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/ingest/{task_id}").json()
        if last.get("status") != "running":
            return last
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 在 {timeout}s 内未完成：{last}")


def _failed_detail(task: dict) -> dict:
    """异步 failed 任务 → 与旧同步 HTTPException 口径对齐的错误详情（供断言复用）。"""
    err = task.get("error") or {}
    return {
        "task_id": task.get("id"),
        "status": task.get("status"),
        "stage": err.get("stage"),
        "code": err.get("code"),
        "message": err.get("message"),
        "hint": err.get("hint"),
        "stages": task.get("stages"),
    }


def _inbox() -> Path:
    return _ingest_dir() / "inbox"


def _snapshot(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _sine_wav(path: Path, *, seconds: float = 0.4, rate: int = 16000) -> Path:
    """合成单声道正弦波 WAV（无第三方依赖，用作音视频 fixture）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = b"".join(
            int(12000 * math.sin(2 * math.pi * 440 * i / rate)).to_bytes(2, "little", signed=True)
            for i in range(int(rate * seconds))
        )
        wf.writeframes(frames)
    return path


def _fake_downloader(calls: list | None = None, *, duration_s: float = 11.0):
    """替身下载器：写一个合成音频到 work_dir/source.m4a 并返回元数据。"""

    def download(url: str, dest_dir: Path) -> dict:
        if calls is not None:
            calls.append({"url": url, "dest_dir": Path(dest_dir)})
        dest = Path(dest_dir) / "source.m4a"
        _sine_wav(dest)
        return {
            "path": dest,
            "title": "合成测试音视频",
            "duration_s": duration_s,
            "extractor": "FakeExtractor",
            "webpage_url": url,
            "filesize_bytes": dest.stat().st_size,
        }

    return download


def _fake_extractor(calls: list | None = None):
    def extract(src: Path, out_wav: Path) -> dict:
        if calls is not None:
            calls.append({"src": Path(src), "out": Path(out_wav)})
        _sine_wav(out_wav)
        return {
            "path": Path(out_wav),
            "sample_rate": 16000,
            "channels": 1,
            "size_bytes": Path(out_wav).stat().st_size,
            "extract_s": 0.01,
        }

    return extract


def _fake_transcriber(segments=None, *, raise_exc=None, language="zh"):
    calls: list[dict] = []

    def transcribe(wav_path: Path, params: dict):
        calls.append({"wav": Path(wav_path), "params": dict(params)})
        if raise_exc is not None:
            raise raise_exc
        segs = FAKE_SEGMENTS if segments is None else segments
        return (
            [dict(s) for s in segs],
            {
                "language": language,
                "language_probability": 0.98,
                "audio_duration_s": 11.0,
            },
        )

    transcribe.calls = calls
    return transcribe


@contextmanager
def _local_site(routes: dict):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            route = routes.get(self.path.split("?")[0])
            if route is None:
                self.send_response(404)
                body = b"<html><body>not found</body></html>"
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            status, ctype, body = route
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------- 1. URL 识别与降级路由 ----------


def test_media_url_detection():
    assert media.is_media_url("https://v.douyin.com/abc123/")
    assert media.is_media_url("https://www.douyin.com/video/123456")
    assert media.is_media_url("https://www.youtube.com/watch?v=abc")
    assert media.is_media_url("https://youtu.be/abc")
    assert media.is_media_url("https://www.bilibili.com/video/BV1xx")
    assert media.is_media_url("https://example.com/clip.mp4")
    assert media.is_media_url("https://example.com/audio/x.MP3")
    # 普通网页不误判
    assert not media.is_media_url("https://example.com/article.html")
    assert not media.is_media_url("https://example.com/")
    # 非 http/https 不按媒体链处理（交给原网页抓取的协议校验）
    assert not media.is_media_url("ftp://example.com/a.mp4")
    assert not media.is_media_url("")


def test_audio_content_type_response_routes_to_media_pipeline():
    routes = {"/stream": (200, "audio/mpeg", b"ID3fake-audio-bytes")}
    calls: list = []
    fake_scr = _fake_transcriber()
    with _local_site(routes) as base:
        import backend.media as media_mod

        orig_dl, orig_ex, orig_tr = (
            media_mod.default_downloader,
            media_mod.extract_audio,
            media_mod.default_transcriber,
        )
        media_mod.default_downloader = _fake_downloader(calls)
        media_mod.extract_audio = _fake_extractor()
        media_mod.default_transcriber = fake_scr
        try:
            r = client.post("/ingest", json={"url": f"{base}/stream"})
            assert r.status_code == 200, r.text
            task = _wait_task(r.json()["id"])
        finally:
            media_mod.default_downloader, media_mod.extract_audio = orig_dl, orig_ex
            media_mod.default_transcriber = orig_tr
    assert task["status"] == "pending" and task["execution"] == "async"
    assert task["source"]["type"] == "media"
    assert task["source"]["url"] == f"{base}/stream"
    assert calls and calls[0]["url"] == f"{base}/stream"
    stage_names = [s["name"] for s in task["stages"]]
    assert stage_names[0] == "fetch" and task["stages"][0]["status"] == "media_detected"
    assert "download" in stage_names and "transcribe" in stage_names


# ---------- 2. 媒体全链（替身）：阶段耗时 + 转录带时间戳 + 待审不落盘 ----------


def test_media_url_ingest_full_chain_pending_with_stages_and_timestamps(monkeypatch):
    client.post("/sandbox/reset")
    before_source = _snapshot(SAMPLE_VAULT)
    dl_calls: list = []
    ex_calls: list = []
    tr = _fake_transcriber()
    monkeypatch.setattr(media, "default_downloader", _fake_downloader(dl_calls))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor(ex_calls))
    monkeypatch.setattr(media, "default_transcriber", tr)

    url = "https://www.douyin.com/video/7000000000000000001"
    r = client.post("/ingest", json={"url": url})
    assert r.status_code == 200, r.text
    accepted = r.json()
    # 异步契约：立即返回 running + execution=async + 当前阶段，不阻塞等下载/转写
    assert accepted["status"] == "running" and accepted["execution"] == "async"
    assert accepted["current_stage"] == "download"
    assert accepted["draft"] is None and accepted["precheck"] is None
    assert accepted["stages"][-1]["name"] == "download"
    assert accepted["stages"][-1]["status"] == "running"
    assert accepted["id"].startswith("ing-")
    task = _wait_task(accepted["id"])

    assert task["status"] == "pending" and task["execution"] == "async"
    assert task["current_stage"] is None
    assert task["id"] == accepted["id"]
    # 源与媒体块
    assert task["source"]["type"] == "media"
    assert task["source"]["url"] == url
    assert task["source"]["duration_s"] == 11.0
    assert task["source"]["asr_model"] == "large-v3"
    m = task["media"]
    assert m["source_kind"] == "url"
    assert m["download"]["downloaded_path"] == f"media/{task['id']}/source.m4a"
    assert m["audio"]["path"] == f"media/{task['id']}/audio.wav"
    assert m["audio"]["sample_rate"] == 16000 and m["audio"]["channels"] == 1
    asr = m["asr"]
    assert asr["model"] == "large-v3"
    assert asr["model_revision"] == media.PINNED_MODEL_REVISIONS["large-v3"]
    assert asr["device"] == "cpu" and asr["compute_type"] == "int8"
    assert asr["language"] == "zh"
    assert asr["segment_count"] == 3
    assert asr["chars"] == sum(len(s["text"]) for s in FAKE_SEGMENTS)
    assert asr["timestamps_path"] == f"media/{task['id']}/transcript.txt"
    assert asr["transcript_path"] == f"media/{task['id']}/transcript.json"
    assert asr["transcribe_s"] >= 0
    # 阶段与耗时如实
    stages = task["stages"]
    assert [s["name"] for s in stages] == [
        "download",
        "audio_extract",
        "transcribe",
        "refine",
        "precheck",
    ]
    assert all(s["status"] == "done" for s in stages)
    assert all(isinstance(s["duration_ms"], int) and s["duration_ms"] >= 0 for s in stages)
    assert task["duration_ms"] >= 0 and task["error"] is None
    # 转录带时间戳落盘在沙盒 ingest 目录
    media_dir = _ingest_dir() / "media" / task["id"]
    ts_lines = (media_dir / "transcript.txt").read_text(encoding="utf-8").strip().splitlines()
    assert len(ts_lines) == 3
    assert all(TS_LINE_RE.match(line) for line in ts_lines)
    assert ts_lines[1].startswith("[00:02.4 -> 00:07.5]")
    segments_json = json.loads((media_dir / "transcript.json").read_text(encoding="utf-8"))
    assert [s["text"] for s in segments_json["segments"]] == [s["text"] for s in FAKE_SEGMENTS]
    assert (media_dir / "audio.wav").is_file() and (media_dir / "source.m4a").is_file()
    # 素材进现有提炼/预检
    draft = task["draft"]
    assert draft["mode"] == "extractive"
    assert draft["source"]["type"] == "media"
    assert "本地模型服务端口迁移" in draft["content"]
    assert f"来源：{url}" in draft["content"]
    assert task["precheck"]["ran"] is True
    assert "input" not in task or task["input"]["source_chars"] == asr["chars"]
    # 默认不落盘：沙盒仍与源一致、sample-vault 零改动
    sandbox_snapshot = {k: v for k, v in _snapshot(_sandbox()).items() if k != ".memlayers-source"}
    assert sandbox_snapshot == before_source
    assert _snapshot(SAMPLE_VAULT) == before_source
    # 产物不进 vault、不进仓库：只在 ingest/media/<task_id>/（与沙盒同级目录）
    assert not any(p.startswith("media/") for p in sandbox_snapshot)
    assert _ingest_dir().parent == _sandbox().parent
    assert SAMPLE_VAULT.resolve() not in media_dir.resolve().parents
    assert _sandbox().resolve() not in media_dir.resolve().parents
    # 待审列表/详情可查
    listing = client.get("/ingest", params={"status": "pending"}).json()
    assert listing["count"] == 1
    item = listing["items"][0]
    assert item["source_type"] == "media" and item["asr_model"] == "large-v3"
    assert item["segment_count"] == 3 and item["media_duration_s"] == 11.0

    # approve 才写沙盒（只写副本）
    r2 = client.post(f"/ingest/{task['id']}/approve")
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "approved"
    assert _snapshot(SAMPLE_VAULT) == before_source


def test_media_ingest_llm_refine_receives_transcript(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("MEMLAYERS_LLM_MODEL", "fake-model")
    monkeypatch.setenv("MEMLAYERS_LLM_API_KEY", FAKE_LLM_KEY)
    calls: list = []

    def fake_llm(cfg, messages):
        calls.append(messages)
        return json.dumps(
            {"title": "端口迁移", "points": ["8080 改到 9999", "客户端同步更新"], "suggested_layer": "L1"},
            ensure_ascii=False,
        )

    monkeypatch.setattr(ingest, "chat_completion", fake_llm)
    monkeypatch.setattr(media, "default_downloader", _fake_downloader())
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(media, "default_transcriber", _fake_transcriber())

    r = client.post("/ingest", json={"url": "https://example.com/demo.mp4"})
    assert r.status_code == 200, r.text
    task = _wait_task(r.json()["id"])
    assert task["status"] == "pending", task.get("error")
    assert task["draft"]["mode"] == "llm"
    assert task["draft"]["title"] == "端口迁移"
    sent = json.dumps(calls[0], ensure_ascii=False)
    assert "今天讲本地模型服务端口迁移" in sent
    assert "音视频自动转录文本" in sent
    assert "https://example.com/demo.mp4" in sent
    assert FAKE_LLM_KEY not in json.dumps(task, ensure_ascii=False)


# ---------- 3. 降级三档：下载失败 / ASR 失败 / 缺依赖 ----------


def test_download_failure_keeps_failed_task_and_hints_manual_feed(monkeypatch):
    before_source = _snapshot(SAMPLE_VAULT)

    def boom(url, dest_dir):
        raise media.MediaError(
            "音视频下载失败：站点要求登录态/新鲜 Cookie（反爬或登录墙），本工具不做反爬对抗。详情：Fresh cookies needed",
            stage="download",
            code="cookies_required",
            status_code=422,
        )

    monkeypatch.setattr(media, "default_downloader", boom)
    r = client.post("/ingest", json={"url": "https://v.douyin.com/abc/"})
    assert r.status_code == 200, r.text  # 异步：先返回 running 任务，失败在轮询里可见
    assert r.json()["status"] == "running"
    task_id = r.json()["id"]
    # failed 任务保留可查（GET 轮询到 failed，错误详情含阶段/错误码/降级提示）
    task = _wait_task(task_id)
    assert task["status"] == "failed", task.get("error")
    detail = _failed_detail(task)
    assert detail["status"] == "failed" and detail["stage"] == "download"
    assert detail["code"] == "cookies_required"
    assert "text 模式" in detail["hint"] and "media_file" in detail["hint"]
    assert task["error"]["stage"] == "download" and task["error"]["code"] == "cookies_required"
    assert task["error"]["hint"] == detail["hint"] and task["error"]["message"]
    assert task["stages"] == detail["stages"]
    assert task["stages"][0]["name"] == "download" and task["stages"][0]["status"] == "failed"
    assert task["draft"] is None and task["precheck"] is None
    assert task["source"]["url"] == "https://v.douyin.com/abc/"
    failed_list = client.get("/ingest", params={"status": "failed"}).json()
    assert failed_list["count"] == 1
    assert failed_list["items"][0]["id"] == task_id
    assert failed_list["items"][0]["error_stage"] == "download"
    # 不落盘、不静默
    assert client.get("/memories").json()["count"] == 14
    assert _snapshot(SAMPLE_VAULT) == before_source
    # 非 pending 不能 approve/discard
    assert client.post(f"/ingest/{task_id}/approve").status_code == 409
    assert client.post(f"/ingest/{task_id}/discard").status_code == 409


def test_download_error_classification():
    assert media._classify_download_error("ERROR: Fresh cookies are needed")[0] == "cookies_required"
    assert media._classify_download_error("ERROR: login required")[0] == "cookies_required"
    assert media._classify_download_error("ERROR: Unsupported URL: https://x")[0] == "unsupported_url"
    assert media._classify_download_error("ERROR: HTTP Error 404: Not Found")[0] == "not_found"
    assert media._classify_download_error("ERROR: HTTP Error 403: Forbidden")[0] == "blocked"
    code, _, status = media._classify_download_error("ERROR: Read timed out")
    assert code == "timeout" and status == 502
    assert media._classify_download_error("something else")[0] == "download_failed"
    # 错误详情里的 URL 查询串要脱敏
    scrubbed = media._scrub_urls("failed on https://cdn.example.com/x/media-audio/?token=secret&a=1 boom")
    assert "token=secret" not in scrubbed and "https://cdn.example.com/x/media-audio/" in scrubbed


def test_asr_failure_keeps_failed_task_with_device_hint(monkeypatch):
    monkeypatch.setattr(media, "default_downloader", _fake_downloader())
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(
        media,
        "default_transcriber",
        _fake_transcriber(raise_exc=RuntimeError("CUDA failed: out of memory")),
    )
    r = client.post("/ingest", json={"url": "https://example.com/a.mp4"})
    assert r.status_code == 200, r.text
    task = _wait_task(r.json()["id"])
    detail = _failed_detail(task)
    assert detail["status"] == "failed" and detail["stage"] == "transcribe"
    assert detail["code"] == "asr_error"
    assert "MEMLAYERS_ASR_DEVICE=cpu" in detail["hint"]
    stages = detail["stages"]
    assert [s["name"] for s in stages] == ["download", "audio_extract", "transcribe"]
    assert [s["status"] for s in stages] == ["done", "done", "failed"]
    assert task["status"] == "failed" and task["draft"] is None
    assert task["error"]["stage"] == "transcribe"
    assert client.get("/ingest", params={"status": "failed"}).json()["count"] == 1


def test_missing_optional_dependency_reports_install_hint(monkeypatch):
    real_import = media.importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name in ("yt_dlp", "faster_whisper"):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(media.importlib, "import_module", fake_import)
    r = client.post("/ingest", json={"url": "https://example.com/a.mp4"})
    assert r.status_code == 200, r.text
    task = _wait_task(r.json()["id"])
    detail = _failed_detail(task)
    assert detail["stage"] == "download" and detail["code"] == "missing_dependency", task.get("error")
    assert "requirements-media.txt" in detail["hint"] and "text 模式" in detail["hint"]
    assert task["status"] == "failed"

    # 只缺 faster-whisper：下载/抽音频走替身，转录段报缺依赖
    monkeypatch.setattr(media, "default_downloader", _fake_downloader())
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    r2 = client.post("/ingest", json={"url": "https://example.com/b.mp4"})
    assert r2.status_code == 200, r2.text
    task2 = _wait_task(r2.json()["id"])
    detail2 = _failed_detail(task2)
    assert detail2["stage"] == "transcribe" and detail2["code"] == "missing_dependency"
    assert "faster-whisper" in detail2["message"]


def test_empty_transcript_fails_explicitly(monkeypatch):
    monkeypatch.setattr(media, "default_downloader", _fake_downloader())
    monkeypatch.setattr(media, "extract_audio", _fake_extractor())
    monkeypatch.setattr(media, "default_transcriber", _fake_transcriber(segments=[]))
    r = client.post("/ingest", json={"url": "https://example.com/silent.mp4"})
    assert r.status_code == 200, r.text
    task = _wait_task(r.json()["id"])
    detail = _failed_detail(task)
    assert detail["status"] == "failed" and detail["code"] == "empty_transcript"
    assert client.get("/ingest", params={"status": "failed"}).json()["count"] == 1


# ---------- 4. media_file 本地投喂（降级第三档：手动投喂文件） ----------


def test_media_file_ingest_from_inbox_skips_download(monkeypatch):
    inbox = _inbox()
    inbox.mkdir(parents=True, exist_ok=True)
    _sine_wav(inbox / "合成素材.wav")
    dl_calls: list = []
    ex_calls: list = []
    monkeypatch.setattr(media, "default_downloader", _fake_downloader(dl_calls))
    monkeypatch.setattr(media, "extract_audio", _fake_extractor(ex_calls))
    monkeypatch.setattr(media, "default_transcriber", _fake_transcriber())

    r = client.post("/ingest", json={"media_file": "合成素材.wav"})
    assert r.status_code == 200, r.text
    accepted = r.json()
    assert accepted["status"] == "running" and accepted["execution"] == "async"
    task = _wait_task(accepted["id"])
    assert task["status"] == "pending"
    assert task["source"]["type"] == "media"
    assert task["source"]["url"] is None
    assert task["source"]["media_file"] == "合成素材.wav"
    assert task["media"]["source_kind"] == "file"
    assert task["media"]["download"]["skipped"] is True
    assert dl_calls == []  # 不走下载
    assert ex_calls and ex_calls[0]["src"].name == "合成素材.wav"
    stages = task["stages"]
    assert stages[0]["name"] == "download" and stages[0]["status"] == "skipped"
    assert "本地媒体文件（合成素材.wav）转录" in task["draft"]["content"]
    assert task["draft"]["title"] == "合成素材"


def test_media_file_validation_rejects_bad_names_and_missing():
    inbox = _inbox()
    inbox.mkdir(parents=True, exist_ok=True)
    _sine_wav(inbox / "ok.wav")
    # 路径穿越 / 带目录 / 后缀不对 / 不存在
    for bad in ("../ok.wav", "sub/ok.wav", "C:\\x\\ok.wav", "ok.txt", "missing.wav", ".."):
        r = client.post("/ingest", json={"media_file": bad})
        assert r.status_code == 400, bad
        assert "降级建议" in r.json()["detail"]
    # 三选一校验
    r = client.post("/ingest", json={"media_file": "ok.wav", "text": "x"})
    assert r.status_code == 400 and "二选一" in r.json()["detail"]
    r = client.post("/ingest", json={})
    assert r.status_code == 400 and "至少提供一个" in r.json()["detail"]
    # 校验失败不建任务
    assert client.get("/ingest").json()["count"] == 0


# ---------- 5. 转录细节：时间戳、截断、参数透传 ----------


def test_transcribe_audio_timestamps_and_speed_metadata(tmp_path):
    tr = _fake_transcriber()
    result = media.transcribe_audio(tmp_path / "audio.wav", params=media.asr_config(), transcriber=tr)
    assert result["model"] == "large-v3"
    assert result["model_revision"] == media.PINNED_MODEL_REVISIONS["large-v3"]
    assert result["segment_count"] == 3
    lines = result["timestamps_text"].splitlines()
    assert lines[0].startswith("[00:00.0 -> 00:02.4] 今天讲本地模型服务端口迁移")
    assert lines[2].startswith("[00:07.5 -> 00:11.0] 客户端要同步更新连接地址")
    assert result["speed_x_realtime"] is not None and result["speed_x_realtime"] > 0
    assert tr.calls[0]["params"]["device"] == "cpu"
    assert tr.calls[0]["params"]["compute_type"] == "int8"
    assert tr.calls[0]["params"]["language"] is None  # 默认 auto 检测


def test_asr_config_env_overrides(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_ASR_MODEL", "medium")
    monkeypatch.setenv("MEMLAYERS_ASR_DEVICE", "cuda")
    monkeypatch.setenv("MEMLAYERS_ASR_COMPUTE_TYPE", "int8_float16")
    monkeypatch.setenv("MEMLAYERS_ASR_LANGUAGE", "zh")
    monkeypatch.setenv("MEMLAYERS_ASR_CPU_THREADS", "12")
    cfg = media.asr_config()
    assert cfg["model"] == "medium" and cfg["device"] == "cuda"
    assert cfg["compute_type"] == "int8_float16" and cfg["language"] == "zh"
    assert cfg["cpu_threads"] == 12
    assert cfg["revision"] is None  # 非锁定档位不强行 pin
    monkeypatch.delenv("MEMLAYERS_ASR_MODEL", raising=False)
    monkeypatch.delenv("MEMLAYERS_ASR_REVISION", raising=False)
    default_cfg = media.asr_config()
    assert default_cfg["model"] == "large-v3"
    assert default_cfg["revision"] == media.PINNED_MODEL_REVISIONS["large-v3"]


def test_transcript_material_is_truncated_but_full_text_kept_in_files(tmp_path):
    long_text = "长" * 500
    segs = [{"start": float(i), "end": float(i + 1), "text": long_text} for i in range(100)]
    tr = _fake_transcriber(segments=segs)
    result = media.transcribe_audio(tmp_path / "a.wav", params=media.asr_config(), transcriber=tr)
    result = media.postprocess_transcript(result)
    assert result["text_truncated"] is True
    assert len(result["material"]) == ingest.MAX_SOURCE_CHARS
    assert result["chars"] == 500 * 100
    files = media.write_transcript_files(tmp_path, result)
    full = json.loads(files["json_path"].read_text(encoding="utf-8"))
    assert len(full["segments"]) == 100


# ---------- 6. 真实 ffmpeg 抽音频（有环境时跑，合成 wav fixture） ----------


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="本机没有 ffmpeg")
def test_real_ffmpeg_extracts_16k_mono_wav(tmp_path):
    src = _sine_wav(tmp_path / "src.wav", seconds=0.3, rate=44100)
    out = tmp_path / "audio.wav"
    info = media.extract_audio(src, out)
    assert out.is_file() and out.stat().st_size > 0
    assert info["sample_rate"] == 16000 and info["channels"] == 1
    with wave.open(str(out), "rb") as wf:
        assert wf.getframerate() == 16000
        assert wf.getnchannels() == 1
        assert wf.getnframes() > 0
    # 坏输入明确报错
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not-a-wav")
    with pytest.raises(media.MediaError) as excinfo:
        media.extract_audio(bad, tmp_path / "x.wav")
    assert excinfo.value.stage == "audio_extract" and excinfo.value.code == "ffmpeg_error"


def test_media_ingest_routes_require_bearer(monkeypatch):
    monkeypatch.setenv("MEMLAYERS_TOKEN", "test-fake-token-not-a-real-secret")
    r = client.post("/ingest", json={"media_file": "x.wav"})
    assert r.status_code == 401
    assert client.get("/ingest", params={"status": "failed"}).status_code == 401
