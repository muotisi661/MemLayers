"""M14 音视频段：yt-dlp 下载 → ffmpeg 抽音频 → faster-whisper 本地转录。

可选依赖（不污染核心依赖；见 pyproject.toml `[project.optional-dependencies].media`
与 requirements-media.txt，全部锁版本）：
- yt-dlp==2026.12.12
- faster-whisper==1.2.1

口径：
- 只落沙盒链路：媒体文件与转录产物存 ingest_dir()/media/<task_id>/，不进仓库与 vault；
- 失败不静默：下载/抽音频/转录失败一律抛 MediaError（明确中文原因 + 阶段 + 降级建议），
  由 ingest 层落一条 status=failed 的任务供查询；
- 不做反爬对抗：yt-dlp 只走默认参数，不抓浏览器 cookie、不自动登录，也不模拟人工；
  被反爬/登录态拦下就明确报错并提示手动投喂文件或转录文本；
- 转录带时间戳：segments（start/end/text）同时落 transcript.json 与带时间戳 transcript.txt；
- ASR 档位：默认 large-v3（准确率优先），来源官方 HF 仓库 Systran/faster-whisper-large-v3
  并锁 commit；设备默认 CPU + int8（6GB 显存放不下大模型时如实记录实际档位与耗时）。
"""

from __future__ import annotations

import importlib
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path

from .ingest import IngestError, MAX_SOURCE_CHARS

# 模型来源与锁版本：官方 Systran/faster-whisper-large-v3 的 commit（2023-11-23 快照）
DEFAULT_ASR_MODEL = "large-v3"
PINNED_MODEL_REVISIONS = {
    "large-v3": "edaa852ec7e145841d8ffdb056a99866b5f0a478",
}
DEFAULT_ASR_DEVICE = "cpu"
DEFAULT_ASR_COMPUTE_TYPE = "int8"

# 手动投喂降级提示（下载/抽音频/转录失败时随错误一起返回，不静默）
HINT_MANUAL_FEED = (
    "可改用 POST /ingest 的 text 模式粘贴转录文本，"
    "或把音视频文件放进 .sandbox/ingest/inbox/ 后用 media_file 投喂"
)

# 直链媒体扩展名（按 URL 路径后缀判断）
MEDIA_EXTENSIONS = (
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".m4v",
    ".avi",
    ".flv",
    ".ts",
    ".mp3",
    ".m4a",
    ".wav",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
    ".wma",
)

# 已知视频/音频平台站点：这些域名的页面链接直接交给 yt-dlp 解析
VIDEO_SITE_HOSTS = (
    "douyin.com",
    "iesdouyin.com",
    "youtube.com",
    "youtu.be",
    "bilibili.com",
    "b23.tv",
    "kuaishou.com",
    "xiaohongshu.com",
    "xhslink.com",
    "weibo.com",
    "vimeo.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
)

_ASR_LANGUAGE_AUTO = ("", "auto", "none")


class MediaError(IngestError):
    """媒体链路显式错误：带阶段（stage）、错误码（code）与降级提示（hint）。"""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        code: str,
        hint: str = HINT_MANUAL_FEED,
        status_code: int = 422,
    ):
        super().__init__(message, status_code)
        self.stage = stage
        self.code = code
        self.hint = hint


def _env_str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


def is_media_url(url: str) -> bool:
    """判断 URL 是否音视频：路径扩展名命中媒体后缀，或域名属于已知视频站点。"""
    raw = (url or "").strip()
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https"):
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if any(host == h or host.endswith("." + h) for h in VIDEO_SITE_HOSTS):
        return True
    path = (parts.path or "").lower()
    return any(path.endswith(ext) for ext in MEDIA_EXTENSIONS)


def _scrub_urls(text: str, limit: int = 300) -> str:
    """错误详情脱敏：去掉 URL 查询串（可能含签名/令牌），折叠空白并截断。"""

    def _trim(match: re.Match) -> str:
        url = match.group(0)
        parts = urllib.parse.urlsplit(url)
        clean = f"{parts.scheme}://{parts.netloc}{parts.path}"
        return clean

    cleaned = re.sub(r"https?://[^\s'\"<>]+", _trim, str(text or ""))
    # 顺带抹掉裸查询串（yt-dlp 报错里常见 `?a=6383&...&rc=签名` 片段）
    cleaned = re.sub(r"\?[^\s'\"<>]{8,}", "?…", cleaned)
    return " ".join(cleaned.split())[:limit]


def _classify_download_error(message: str) -> tuple[str, str, int]:
    """按 yt-dlp 报错文案归类：返回（错误码, 中文原因, HTTP 状态码）。"""
    low = (message or "").lower()
    if "cookie" in low or "login" in low or "sign in" in low or "logged in" in low:
        return (
            "cookies_required",
            "站点要求登录态/新鲜 Cookie（反爬或登录墙），本工具不做反爬对抗",
            422,
        )
    if "unsupported url" in low:
        return "unsupported_url", "yt-dlp 不支持该链接（无可用提取器）", 422
    if "404" in low or "not found" in low or "removed" in low or "deleted" in low:
        return "not_found", "链接内容不存在或已失效（404/已删除）", 422
    if "403" in low or "forbidden" in low or "blocked" in low or "captcha" in low:
        return "blocked", "站点拒绝了访问（403/风控拦截）", 422
    if "timeout" in low or "timed out" in low:
        return "timeout", "下载超时", 502
    return "download_failed", "音视频下载失败", 502


def asr_config() -> dict:
    """ASR 运行参数（全部可用环境变量覆盖，默认准确率优先的 large-v3 + CPU int8）。"""
    model = _env_str("MEMLAYERS_ASR_MODEL", DEFAULT_ASR_MODEL)
    revision = _env_str("MEMLAYERS_ASR_REVISION", "")
    if not revision and model in PINNED_MODEL_REVISIONS:
        revision = PINNED_MODEL_REVISIONS[model]
    device = _env_str("MEMLAYERS_ASR_DEVICE", DEFAULT_ASR_DEVICE).lower()
    compute = _env_str("MEMLAYERS_ASR_COMPUTE_TYPE", DEFAULT_ASR_COMPUTE_TYPE).lower()
    language = _env_str("MEMLAYERS_ASR_LANGUAGE", "auto")
    lang = None if language.lower() in _ASR_LANGUAGE_AUTO else language
    threads_raw = _env_str("MEMLAYERS_ASR_CPU_THREADS", "0")
    try:
        cpu_threads = int(threads_raw)
    except ValueError:
        cpu_threads = 0
    return {
        "model": model,
        "revision": revision or None,
        "device": device,
        "compute_type": compute,
        "language": lang,
        "cpu_threads": max(0, cpu_threads),
        "download_root": _env_str("MEMLAYERS_ASR_DOWNLOAD_ROOT", "") or None,
    }


def _ffmpeg_exe() -> str:
    """定位 ffmpeg：优先 MEMLAYERS_FFMPEG，其次 PATH。"""
    configured = _env_str("MEMLAYERS_FFMPEG", "")
    if configured:
        if Path(configured).is_file() or shutil.which(configured):
            return configured
        raise MediaError(
            f"音视频处理失败：MEMLAYERS_FFMPEG 指向的 ffmpeg 不存在（{configured}）",
            stage="audio_extract",
            code="ffmpeg_missing",
            hint="安装 ffmpeg 并加入 PATH，或用 MEMLAYERS_FFMPEG 指定可执行文件路径；" + HINT_MANUAL_FEED,
        )
    found = shutil.which("ffmpeg")
    if not found:
        raise MediaError(
            "音视频处理失败：未找到 ffmpeg（PATH 里没有）",
            stage="audio_extract",
            code="ffmpeg_missing",
            hint="安装 ffmpeg 并加入 PATH；" + HINT_MANUAL_FEED,
        )
    return found


def default_downloader(url: str, dest_dir: Path) -> dict:
    """用 yt-dlp（锁版本，默认参数）下载音视频到 dest_dir；失败抛 MediaError。

    只下载不推进任何反爬：不带 cookie、不登录、不接管浏览器会话。
    """
    try:
        yt_dlp = importlib.import_module("yt_dlp")
    except ImportError as exc:  # 可选依赖未装：如实报错，不静默
        raise MediaError(
            "音视频下载不可用：未安装可选依赖 yt-dlp",
            stage="download",
            code="missing_dependency",
            hint="安装可选依赖：pip install -e \".[media]\"（或 pip install -r requirements-media.txt）；"
            + HINT_MANUAL_FEED,
        ) from exc

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": "bestaudio/best",
        "outtmpl": {"default": str(dest_dir / "source.%(ext)s")},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 2,
        "socket_timeout": 20,
        "windowsfilenames": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
    except Exception as exc:  # yt_dlp.utils.DownloadError 及子类
        raw = str(exc)
        code, reason, status = _classify_download_error(raw)
        detail = _scrub_urls(re.sub(r"^ERROR:\s*", "", raw))
        raise MediaError(
            f"音视频下载失败：{reason}。详情：{detail or type(exc).__name__}",
            stage="download",
            code=code,
            status_code=status,
        ) from exc

    entries = info.get("entries") if isinstance(info.get("entries"), list) else None
    if entries:
        info = next((e for e in entries if isinstance(e, dict)), {}) or {}
    candidates = sorted(
        (p for p in dest_dir.glob("source.*") if p.is_file() and p.stat().st_size > 0),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise MediaError(
            "音视频下载失败：yt-dlp 未产出任何媒体文件",
            stage="download",
            code="no_file",
        )
    path = candidates[0]
    duration = info.get("duration")
    try:
        duration_s = round(float(duration), 1) if duration is not None else None
    except (TypeError, ValueError):
        duration_s = None
    return {
        "path": path,
        "title": (info.get("title") or "").strip()[:120] or None,
        "duration_s": duration_s,
        "extractor": (info.get("extractor_key") or info.get("extractor") or "").strip() or None,
        "webpage_url": info.get("webpage_url") or None,
        "filesize_bytes": path.stat().st_size,
    }


def extract_audio(src: Path, out_wav: Path, *, runner=None) -> dict:
    """ffmpeg 抽 16kHz 单声道 PCM WAV；失败抛 MediaError。"""
    ffmpeg = _ffmpeg_exe()
    out_wav = Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-vn",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
        str(out_wav),
    ]
    run = runner or subprocess.run
    started = time.monotonic()
    try:
        proc = run(cmd, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError(
            f"抽音频失败：{_scrub_urls(str(exc)) or type(exc).__name__}",
            stage="audio_extract",
            code="ffmpeg_error",
        ) from exc
    elapsed = round(time.monotonic() - started, 3)
    if getattr(proc, "returncode", 1) != 0 or not out_wav.is_file() or out_wav.stat().st_size <= 0:
        detail = _scrub_urls((proc.stderr or "").strip().splitlines()[-1] if proc.stderr else "")
        raise MediaError(
            f"抽音频失败：ffmpeg 返回 {getattr(proc, 'returncode', '?')}（{detail or '无输出'}）",
            stage="audio_extract",
            code="ffmpeg_error",
        )
    return {
        "path": out_wav,
        "sample_rate": 16000,
        "channels": 1,
        "size_bytes": out_wav.stat().st_size,
        "extract_s": round(elapsed, 3),
    }


def _format_ts(seconds: float) -> str:
    total = max(0.0, float(seconds))
    minutes = int(total // 60)
    secs = total - minutes * 60
    return f"{minutes:02d}:{secs:04.1f}"


def default_transcriber(wav_path: Path, params: dict) -> tuple[list[dict], dict]:
    """faster-whisper 本地转录（返回带时间戳 segments 与语言信息）。"""
    try:
        faster_whisper = importlib.import_module("faster_whisper")
    except ImportError as exc:
        raise MediaError(
            "语音转写不可用：未安装可选依赖 faster-whisper",
            stage="transcribe",
            code="missing_dependency",
            hint="安装可选依赖：pip install -e \".[media]\"（或 pip install -r requirements-media.txt）；"
            + HINT_MANUAL_FEED,
        ) from exc

    kwargs = {
        "device": params["device"],
        "compute_type": params["compute_type"],
    }
    if params.get("cpu_threads"):
        kwargs["cpu_threads"] = params["cpu_threads"]
    if params.get("download_root"):
        kwargs["download_root"] = params["download_root"]
    model = faster_whisper.WhisperModel(
        params["model"], revision=params.get("revision"), **kwargs
    )
    segments_iter, info = model.transcribe(
        str(wav_path),
        language=params.get("language"),
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    segments = []
    for seg in segments_iter:
        text = " ".join((seg.text or "").split())
        if text:
            segments.append(
                {"start": round(float(seg.start), 2), "end": round(float(seg.end), 2), "text": text}
            )
    meta = {
        "language": getattr(info, "language", None) or params.get("language"),
        "language_probability": round(float(getattr(info, "language_probability", 0.0) or 0.0), 4),
        "audio_duration_s": round(float(getattr(info, "duration", 0.0) or 0.0), 2),
    }
    return segments, meta


def transcribe_audio(
    wav_path: Path,
    *,
    params: dict | None = None,
    transcriber=None,
) -> dict:
    """执行转录并生成时间戳文本；失败抛 MediaError（含设备/显存等提示）。"""
    cfg = params if params is not None else asr_config()
    run = transcriber or default_transcriber
    started = time.monotonic()
    try:
        segments, meta = run(Path(wav_path), cfg)
    except MediaError:
        raise
    except Exception as exc:  # 模型下载/加载/OOM 等一律显式报错
        detail = _scrub_urls(str(exc), 200)
        hint = HINT_MANUAL_FEED
        low = detail.lower()
        if "cuda" in low or "out of memory" in low or "cublas" in low:
            hint = (
                "显存不足或 CUDA 运行库缺失：可设 MEMLAYERS_ASR_DEVICE=cpu 与 "
                "MEMLAYERS_ASR_COMPUTE_TYPE=int8 重试；" + HINT_MANUAL_FEED
            )
        elif "connection" in low or "download" in low or "huggingface" in low:
            hint = "ASR 模型下载失败：检查网络/代理后重试；" + HINT_MANUAL_FEED
        raise MediaError(
            f"语音转写失败：{detail or type(exc).__name__}",
            stage="transcribe",
            code="asr_error",
            hint=hint,
            status_code=502,
        ) from exc
    raw_elapsed = max(time.monotonic() - started, 1e-6)
    elapsed = round(raw_elapsed, 3)

    segments = [
        {
            "start": float(s.get("start") or 0.0),
            "end": float(s.get("end") or 0.0),
            "text": " ".join(str(s.get("text") or "").split()),
        }
        for s in (segments or [])
        if str(s.get("text") or "").strip()
    ]
    timestamp_lines = [f"[{_format_ts(s['start'])} -> {_format_ts(s['end'])}] {s['text']}" for s in segments]
    joined = "".join(s["text"] for s in segments)
    audio_duration = float((meta or {}).get("audio_duration_s") or 0.0)
    if not audio_duration and segments:
        audio_duration = segments[-1]["end"]
    speed = round(audio_duration / raw_elapsed, 2) if audio_duration > 0 else None
    model_path = cfg["model"] if os.path.isdir(str(cfg["model"])) else None
    return {
        "model": cfg["model"],
        "model_path": model_path,
        "model_revision": cfg.get("revision"),
        "device": cfg["device"],
        "compute_type": cfg["compute_type"],
        "language": (meta or {}).get("language") or cfg.get("language"),
        "language_probability": (meta or {}).get("language_probability"),
        "transcribe_s": elapsed,
        "audio_duration_s": round(audio_duration, 2),
        "speed_x_realtime": speed,
        "segment_count": len(segments),
        "chars": len(joined),
        "segments": segments,
        "text": joined,
        "timestamps_text": "\n".join(timestamp_lines),
    }


def postprocess_transcript(result: dict) -> dict:
    """截断进提炼的素材上限，并把大字段（segments/全文）留给落盘文件，不进任务 JSON。"""
    text = result.pop("text", "") or ""
    timestamps = result.pop("timestamps_text", "") or ""
    truncated = len(text) > MAX_SOURCE_CHARS
    result["text_truncated"] = truncated
    result["material"] = text[:MAX_SOURCE_CHARS]
    result["timestamps_material"] = timestamps
    return result


def write_transcript_files(dest_dir: Path, result: dict) -> dict:
    """转录产物落盘：transcript.txt（带时间戳）与 transcript.json（完整 segments）。"""
    import json

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    txt_path = dest_dir / "transcript.txt"
    json_path = dest_dir / "transcript.json"
    txt_path.write_text((result.get("timestamps_material") or "").strip() + "\n", encoding="utf-8", newline="\n")
    payload = {
        "model": result.get("model"),
        "model_path": result.get("model_path"),
        "model_revision": result.get("model_revision"),
        "device": result.get("device"),
        "compute_type": result.get("compute_type"),
        "language": result.get("language"),
        "language_probability": result.get("language_probability"),
        "audio_duration_s": result.get("audio_duration_s"),
        "transcribe_s": result.get("transcribe_s"),
        "segments": result.get("segments") or [],
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return {"txt_path": txt_path, "json_path": json_path}


def _rel_to_ingest(path: Path, ingest_root: Path) -> str:
    """产物路径用相对 ingest 目录的 posix 路径记录，避免把宿主绝对路径写进任务。"""
    try:
        return Path(path).resolve().relative_to(Path(ingest_root).resolve()).as_posix()
    except ValueError:
        return Path(path).name


def _emit(on_stage, event: dict) -> None:
    """阶段事件回调（异步摄入实时更新进度用）：回调异常不能打断流水线。"""
    if on_stage is None:
        return
    try:
        on_stage(event)
    except Exception:
        pass


def run_media_pipeline(
    *,
    task_id: str,
    ingest_root: Path,
    url: str | None = None,
    source_file: Path | None = None,
    downloader=None,
    audio_extractor=None,
    transcriber=None,
    asr_params: dict | None = None,
    on_stage=None,
) -> dict:
    """媒体链路核心：下载（或本地文件）→ 抽音频 → 转录；逐步记录阶段与耗时。

    on_stage 非空时按阶段发出事件（stage_start / stage_end，含 name/status/duration_ms/detail），
    供异步摄入把进度实时写进任务 JSON；任一步失败都抛 MediaError（带 stage/code/hint）。
    """
    if (url is None) == (source_file is None):
        raise MediaError("媒体链路需要 url 或 source_file 二选一", stage="download", code="bad_request", status_code=400)
    work_dir = Path(ingest_root) / "media" / task_id
    work_dir.mkdir(parents=True, exist_ok=True)
    stages: list[dict] = []
    media_info: dict = {"kind": "media", "source_kind": "url" if url else "file"}

    # 阶段 1：下载（本地文件模式跳过下载，直接进入抽音频）
    download_meta: dict
    _emit(on_stage, {"type": "stage_start", "name": "download"})
    if url:
        started = time.monotonic()
        do_download = downloader or default_downloader
        try:
            info = do_download(url, work_dir)
        except MediaError as exc:
            entry = _stage("download", "failed", started, exc.message)
            stages.append(entry)
            _emit(on_stage, {"type": "stage_end", **entry})
            exc.stages = stages
            raise
        elapsed = round(time.monotonic() - started, 3)
        src_path = Path(info["path"])
        download_meta = {
            "extractor": info.get("extractor"),
            "title": info.get("title"),
            "duration_s": info.get("duration_s"),
            "filesize_bytes": info.get("filesize_bytes") or (src_path.stat().st_size if src_path.is_file() else None),
            "downloaded_path": _rel_to_ingest(src_path, ingest_root),
            "download_s": elapsed,
        }
        entry = _stage("download", "done", started, f"下载 {download_meta['filesize_bytes'] or 0} 字节")
        stages.append(entry)
        _emit(on_stage, {"type": "stage_end", **entry})
    else:
        src_path = Path(source_file)
        download_meta = {
            "extractor": None,
            "title": src_path.stem,
            "duration_s": None,
            "filesize_bytes": src_path.stat().st_size if src_path.is_file() else None,
            "downloaded_path": None,
            "download_s": 0.0,
            "skipped": True,
        }
        entry = _stage("download", "skipped", None, "本地文件投喂，跳过下载")
        stages.append(entry)
        _emit(on_stage, {"type": "stage_end", **entry})
    media_info["download"] = download_meta

    # 阶段 2：ffmpeg 抽 16k 单声道音频
    _emit(on_stage, {"type": "stage_start", "name": "audio_extract"})
    started = time.monotonic()
    wav_path = work_dir / "audio.wav"
    extractor = audio_extractor or extract_audio
    try:
        audio_info = extractor(src_path, wav_path)
    except MediaError as exc:
        entry = _stage("audio_extract", "failed", started, exc.message)
        stages.append(entry)
        _emit(on_stage, {"type": "stage_end", **entry})
        exc.stages = stages
        raise
    entry = _stage("audio_extract", "done", started, "16kHz 单声道 PCM")
    stages.append(entry)
    _emit(on_stage, {"type": "stage_end", **entry})
    media_info["audio"] = {
        "path": _rel_to_ingest(wav_path, ingest_root),
        "sample_rate": audio_info.get("sample_rate", 16000),
        "channels": audio_info.get("channels", 1),
        "size_bytes": audio_info.get("size_bytes") or (wav_path.stat().st_size if wav_path.is_file() else None),
        "extract_s": audio_info.get("extract_s"),
    }

    # 阶段 3：本地 faster-whisper 转录（带时间戳）
    _emit(on_stage, {"type": "stage_start", "name": "transcribe"})
    started = time.monotonic()
    try:
        result = transcribe_audio(wav_path, params=asr_params, transcriber=transcriber)
    except MediaError as exc:
        entry = _stage("transcribe", "failed", started, exc.message)
        stages.append(entry)
        _emit(on_stage, {"type": "stage_end", **entry})
        exc.stages = stages
        raise
    entry = _stage("transcribe", "done", started, f"模型 {result['model']}，{result['segment_count']} 段")
    stages.append(entry)
    _emit(on_stage, {"type": "stage_end", **entry})
    result = postprocess_transcript(result)
    files = write_transcript_files(work_dir, result)
    media_info["asr"] = {
        "model": result["model"],
        "model_path": result.get("model_path"),
        "model_revision": result["model_revision"],
        "device": result["device"],
        "compute_type": result["compute_type"],
        "language": result["language"],
        "language_probability": result["language_probability"],
        "transcribe_s": result["transcribe_s"],
        "audio_duration_s": result["audio_duration_s"],
        "speed_x_realtime": result["speed_x_realtime"],
        "segment_count": result["segment_count"],
        "chars": result["chars"],
        "text_truncated": result["text_truncated"],
        "timestamps_path": _rel_to_ingest(files["txt_path"], ingest_root),
        "transcript_path": _rel_to_ingest(files["json_path"], ingest_root),
    }
    return {
        "material": result["material"],
        "media": media_info,
        "stages": stages,
    }


def _stage(name: str, status: str, started: float | None, detail: str | None = None) -> dict:
    duration_ms = None
    if started is not None:
        duration_ms = int(round((time.monotonic() - started) * 1000))
    return {"name": name, "status": status, "duration_ms": duration_ms, "detail": detail}
