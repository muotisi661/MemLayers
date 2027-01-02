"""M13+M14 摄入后端核心：任务存储 + 文本/网页/音视频摄入 + 提炼 + 预检。

口径（摄入是 feed 的上游，先审后入）：
- 文本/网页档同步执行：POST /ingest 同步完成抓取/提炼/预检并落成 pending 任务（execution=sync），
  **默认不落盘到记忆库**；只有 approve 才调用 run_feed(apply=True) 写入沙盒副本（见 app.py）；
- 音视频档异步执行（execution=async）：POST /ingest 只做输入校验、建任务并立即返回
  （status=running、current_stage 为当前阶段、worker_pid 记后台进程），下载/抽音频/转录/提炼/预检
  全部在后台线程执行，阶段状态实时写进任务 JSON，GET /ingest/{id} 轮询 current_stage/stages/elapsed_ms；
  结束后 running → pending（待审）或 failed，进程重启/线程丢失的 running 任务由 recover_stale_tasks()
  与读取路径标 failed（error.code=interrupted，不假装还在跑）；
- 任务与候选 JSON 存在沙盒同级目录（默认 .sandbox/ingest，可用 MEMLAYERS_INGEST_DIR 覆盖），
  永不写进源 vault（sample-vault 原件）；媒体文件与转录产物存 ingest_dir()/media/<task_id>/；
- 输入三档：text 直接投喂；url 抓网页抽正文（音视频链路由 M14 media 流水线处理）；M14 新增
  media_file 投喂 inbox 目录里的本地音视频文件。抓取失败抛 IngestError，文案含明确原因与降级建议，不静默；
- 音视频（M14）：yt-dlp 下载 → ffmpeg 抽 16k 单声道 → 本地 faster-whisper 转录（带时间戳）→
  转录文本进现有提炼/预检/待审流程；媒体链路失败落 status=failed 任务供查询（不静默丢弃），
  stages 如实给每阶段状态与耗时；
- 提炼：LLM 走现有 MEMLAYERS_LLM_* 环境变量（复用 answer.llm_config_from_env / chat_completion）；
  未配置、调用失败或返回不可解析时降级为摘录式候选（标题 + 首段 + 来源链接），
  mode=llm|extractive，错误详情不回显密钥；
- 预检：候选与现有库 hybrid 检索比对，标注 similar（已有相似条目路径 + 分数）与
  conflict（同主题不同可判定值：端口/版本/日期/价格/主机，复用 dream 自动口径），只标注不拦截；
- 任务状态：running（后台执行中）/ pending（待审）/ approved / discarded / failed；
  execution 字段：文本/网页档 "sync"，音视频档 "async"。
"""

from __future__ import annotations

import copy
import html as html_lib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from . import __version__, embedding
from .answer import chat_completion, llm_config_from_env
from .dream import KIND_LABELS, KIND_ORDER, _keywords, extract_values
from .indexer import index_path, rebuild_index
from .parser import parse_vault
from .rules import classify
from .sandbox import ensure_sandbox, sandbox_dir
from .search import LOW_CONFIDENCE_HYBRID_MIN_SCORE, search_index

# 抓取上限：单页 2MB 原始 HTML、正文 2 万字符（够提炼，不吞整本书）
MAX_FETCH_BYTES = 2_000_000
MAX_SOURCE_CHARS = 20_000
DEFAULT_FETCH_TIMEOUT_S = 10.0

# 预检：hybrid 检索取前 5 个命中，分数达到无依据阈值（即已被判为有证据）才算相似
SIMILAR_K = 5
SIMILAR_MIN_SCORE = LOW_CONFIDENCE_HYBRID_MIN_SCORE
# 同主题判定：与 dream 自动冲突检测同口径（中文二字组 + 英文词重合数 >= 2）
TOPIC_OVERLAP_MIN = 2

_TASK_ID_RE = re.compile(r"^ing-[0-9a-f]{12}$")
_USER_AGENT = f"MemLayers-Ingest/{__version__} (+https://github.com/muotisi661/MemLayers)"

# 降级建议文案（抓取失败时随错误一起返回，不静默）
_HINT_TEXT_ONLY = "可改用 text 模式直接粘贴正文，或稍后重试"
_HINT_FETCH = "检查链接是否可访问/网络是否通，或改用 text 模式直接粘贴正文"
_HINT_MEDIA = "音视频下载与转写请直接把链接作为 url 投喂（M14 媒体流水线）"
_HINT_BINARY = "仅支持 HTML 网页正文抽取；PDF/二进制文件请先转成文本再用 text 模式接入"
# 媒体链路降级提示（与 media.HINT_MANUAL_FEED 同口径）
_HINT_MANUAL_FEED = (
    "可改用 POST /ingest 的 text 模式粘贴转录文本，"
    "或把音视频文件放进 .sandbox/ingest/inbox/ 后用 media_file 投喂"
)

REFINE_SYSTEM_PROMPT = """你是 MemLayers 内容摄入的提炼助手。阅读用户给的素材，只输出一个 JSON 对象（不要输出解释或代码块以外文字）：
{
  "title": "不超过 40 字的标题",
  "points": ["要点 1", "要点 2", "要点 3"],
  "suggested_layer": "L0|L1|L2|L3"
}
规则：
1. points 3-6 条，每条一行，保留原文关键事实与数字，不得编造素材里没有的内容；
2. suggested_layer：长期约束/偏好进 L0，事实/知识进 L1，索引摘要进 L2，一次性信息进 L3；
3. 只输出 JSON。"""


class IngestError(Exception):
    """摄入流程的显式错误：message 为中文说明，status_code 供 API 映射。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class MediaRedirect(Exception):
    """网页抓取时发现响应是音视频流：交给 M14 媒体流水线（不读正文、不报错）。"""

    def __init__(self, url: str, content_type: str = ""):
        super().__init__(url)
        self.url = url
        self.content_type = content_type


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- 任务存储：沙盒同级目录，不进源 vault ----------


def ingest_dir() -> Path:
    """任务目录：默认沙盒目录的同级 ingest/（reset 沙盒不误删任务）。"""
    raw = os.environ.get("MEMLAYERS_INGEST_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return sandbox_dir().parent / "ingest"


def _task_path(task_id: str) -> Path:
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise IngestError(f"摄入任务 id 非法：{task_id}", 400)
    return ingest_dir() / f"{task_id}.json"


def new_task_id() -> str:
    return "ing-" + uuid.uuid4().hex[:12]


# 任务 JSON 读写互斥（进程内）：轮询读取与后台线程落盘并发时，避免 Windows 上
# os.replace 撞上正在读取的目标文件（共享冲突）而丢写入；跨进程读取用短重试兜底。
_TASK_IO_LOCK = threading.RLock()


def save_task(task: dict) -> Path:
    """写任务 JSON（UTF-8，LF，不转义中文）；先写临时文件再原子替换，轮询读不到半截文件。"""
    path = _task_path(task["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _TASK_IO_LOCK:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(task, fh, ensure_ascii=False, indent=2)
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.01)
    return path


def _elapsed_ms_since(iso_ts: str | None) -> int | None:
    """从 ISO 时间戳算到现在的毫秒数；解析失败返回 None。"""
    try:
        start = datetime.fromisoformat(iso_ts)
    except (TypeError, ValueError):
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return max(0, int(round((datetime.now(timezone.utc) - start).total_seconds() * 1000)))


def _pid_alive(pid: int) -> bool:
    """跨平台判断进程是否仍存活（Windows 用 OpenProcess/GetExitCodeProcess，POSIX 用 kill 0）。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# 进程内活跃后台线程登记表：task_id → 线程（建任务时先登记再写初始 JSON，finally 里移除）
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_THREADS: dict[str, threading.Thread] = {}


def _worker_alive(task: dict) -> bool:
    """running 任务的后台执行者是否还活着：本进程查线程表，跨进程查 worker_pid。"""
    task_id = task.get("id")
    with _ACTIVE_LOCK:
        if task_id in _ACTIVE_THREADS:
            return True
    pid = task.get("worker_pid")
    if pid == os.getpid():
        return False  # 本进程里已没有对应线程（进程重启或线程丢失）
    return _pid_alive(pid)


def _maybe_recover(task: dict) -> dict:
    """running 但后台执行者已不在（进程重启/崩溃/线程丢失）→ 标 failed，不假装还在跑。

    判定线程已不在后必须重读一次磁盘：轮询可能拿到 worker 收尾前读到的陈旧 running 快照，
    此时 worker 已写入终态（pending/failed），直接覆盖会把已完成任务误改成 failed。
    """
    if task.get("status") != "running" or _worker_alive(task):
        return task
    try:
        fresh = _load_raw(task.get("id") or "")
    except IngestError:
        fresh = task
    if fresh.get("status") != "running":
        return fresh
    if fresh is not task and _worker_alive(fresh):
        return fresh
    task = fresh
    stage = task.get("current_stage")
    for st in task.get("stages") or []:
        if st.get("status") == "running":
            st["status"] = "failed"
            if not st.get("detail"):
                st["detail"] = "任务中断（进程重启或后台线程丢失）"
            stage = st.get("name") or stage
    stage = stage or "media"
    elapsed = _elapsed_ms_since(task.get("created_at"))
    task["status"] = "failed"
    task["current_stage"] = None
    task["error"] = {
        "stage": stage,
        "code": "interrupted",
        "message": "摄入任务中断：服务进程重启或后台工作线程丢失，任务未完成（不假装仍在运行）",
        "hint": "重新投喂该链接/文件；已完成阶段的耗时保留在 stages 中",
        "recovered": True,
    }
    task["updated_at"] = now_iso()
    if task.get("duration_ms") is None:
        task["duration_ms"] = elapsed
    save_task(task)
    return task


def recover_stale_tasks() -> list[dict]:
    """扫描全部任务，把 running 且后台执行者已不在的任务标 failed（启动时调用）；返回被恢复的任务。"""
    recovered: list[dict] = []
    directory = ingest_dir()
    if not directory.is_dir():
        return recovered
    for path in sorted(directory.glob("ing-*.json")):
        if not _TASK_ID_RE.match(path.stem):
            continue
        with _TASK_IO_LOCK:
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
        if not isinstance(task, dict) or task.get("status") != "running":
            continue
        if _worker_alive(task):
            continue
        recovered.append(_maybe_recover(task))
    return recovered


def _load_raw(task_id: str) -> dict:
    """按 id 读任务 JSON（不做恢复判定）；不存在或损坏按 404。"""
    path = _task_path(task_id)
    with _TASK_IO_LOCK:
        if not path.is_file():
            raise IngestError(f"摄入任务不存在：{task_id}", 404)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise IngestError(f"摄入任务文件损坏：{task_id}", 404) from exc
    if not isinstance(data, dict):
        raise IngestError(f"摄入任务文件损坏：{task_id}", 404)
    return data


def _decorate_live(task: dict) -> dict:
    """running 任务实时补 elapsed_ms（已用耗时，不落盘），供轮询显示 stage + 耗时。"""
    if task.get("status") == "running":
        elapsed = _elapsed_ms_since(task.get("created_at"))
        if elapsed is not None:
            task["elapsed_ms"] = elapsed
    return task


def load_task(task_id: str) -> dict:
    """按 id 读任务（含中断恢复判定与 running 实时耗时）；不存在或文件损坏按 404。"""
    task = _maybe_recover(_load_raw(task_id))
    return _decorate_live(task)


def wait_for_task(task_id: str, timeout: float = 300.0, interval: float = 0.2) -> dict:
    """阻塞轮询直到任务不再是 running（CLI --wait / 测试用）；超时返回当前任务不抛错。"""
    deadline = time.monotonic() + timeout
    while True:
        task = load_task(task_id)
        if task.get("status") != "running" or time.monotonic() >= deadline:
            return task
        time.sleep(interval)


def list_tasks(status: str | None = None) -> list[dict]:
    """列出任务（按创建时间倒序）；status 过滤 running/pending/approved/discarded/failed。"""
    directory = ingest_dir()
    if not directory.is_dir():
        return []
    tasks = []
    for path in directory.glob("ing-*.json"):
        if not _TASK_ID_RE.match(path.stem):
            continue
        with _TASK_IO_LOCK:
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
        if not isinstance(task, dict):
            continue
        task = _maybe_recover(task)
        if status and task.get("status") != status:
            continue
        tasks.append(task)
    tasks.sort(key=lambda t: (str(t.get("created_at") or ""), str(t.get("id") or "")), reverse=True)
    return tasks


def task_summary(task: dict) -> dict:
    """列表用的任务摘要（不含正文大字段）；running 任务带 current_stage 与实时 elapsed_ms。"""
    draft = task.get("draft") or {}
    pre = task.get("precheck") or {}
    src = task.get("source") or {}
    approval = task.get("approval") or {}
    error = task.get("error") or {}
    asr = ((task.get("media") or {}).get("asr") or {})
    running = task.get("status") == "running"
    elapsed = _elapsed_ms_since(task.get("created_at")) if running else task.get("duration_ms")
    return {
        "id": task.get("id"),
        "status": task.get("status"),
        "execution": task.get("execution"),
        "current_stage": task.get("current_stage") if running else None,
        "elapsed_ms": elapsed,
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "title": task.get("title"),
        "source_type": src.get("type"),
        "source_url": src.get("url"),
        "mode": draft.get("mode"),
        "suggested_layer": draft.get("suggested_layer"),
        "similar_count": len(pre.get("similar") or []),
        "conflict_count": len(pre.get("conflicts") or []),
        "written_path": approval.get("written_path"),
        "error_stage": error.get("stage"),
        "error_code": error.get("code"),
        "media_duration_s": asr.get("audio_duration_s"),
        "asr_model": asr.get("model"),
        "segment_count": asr.get("segment_count"),
        "duration_ms": task.get("duration_ms"),
    }


# ---------- 网页抓取与正文抽取（仅标准库） ----------

_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "svg",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "iframe",
        "template",
        "button",
        "select",
        "textarea",
    }
)
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "pre",
        "tr",
        "td",
        "th",
        "br",
        "section",
        "article",
        "main",
        "figcaption",
        "dt",
        "dd",
        "ul",
        "ol",
        "table",
        "hr",
        "body",
    }
)
_CHARSET_RE = re.compile(rb'charset=["\']?\s*([A-Za-z0-9_\-]+)', re.I)


class _TextExtractor(HTMLParser):
    """最小 HTML 正文抽取器：跳过脚本/导航等噪音，按块级标签断行。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tag_stack: list[str] = []
        self.skip_depth = 0
        self.buffers: dict[str, list[str]] = {"article": [], "main": [], "body": []}
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.in_title = False
        self.in_h1 = False
        self.current = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self.skip_depth += 1
            self.tag_stack.append(tag)
            return
        self.tag_stack.append(tag)
        if tag == "title":
            self.in_title = True
        elif tag == "h1" and not self.h1_parts:
            self.in_h1 = True
        if tag in _BLOCK_TAGS:
            self._flush()

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag.lower() in _BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            if self.skip_depth:
                self.skip_depth -= 1
            self._pop_tag(tag)
            return
        if tag == "title":
            self.in_title = False
        elif tag == "h1":
            self.in_h1 = False
        if tag in _BLOCK_TAGS:
            self._flush()
        self._pop_tag(tag)

    def _pop_tag(self, tag: str) -> None:
        if tag in self.tag_stack:
            for idx in range(len(self.tag_stack) - 1, -1, -1):
                if self.tag_stack[idx] == tag:
                    del self.tag_stack[idx:]
                    return

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.in_h1:
            self.h1_parts.append(data)
        self.current += data

    def _flush(self) -> None:
        line = " ".join(self.current.split())
        self.current = ""
        if not line:
            return
        self.buffers["body"].append(line)
        for container in ("article", "main"):
            if container in self.tag_stack:
                self.buffers[container].append(line)


def _clean_lines(lines: list[str]) -> list[str]:
    """折叠空白、丢弃 1 字残片、去连续重复与短行重复（导航重复项）。"""
    out: list[str] = []
    seen_short: set[str] = set()
    for raw in lines:
        line = " ".join(raw.split())
        if len(line) < 2:
            continue
        if out and line == out[-1]:
            continue
        if len(line) <= 24 and line in seen_short:
            continue
        out.append(line)
        if len(line) <= 24:
            seen_short.add(line)
    return out


def _total_len(lines: list[str]) -> int:
    return sum(len(x) for x in lines)


def extract_html(html_text: str) -> dict:
    """从 HTML 抽正文：优先 <article>，其次 <main>，否则全页；返回 title/h1/text。"""
    parser = _TextExtractor()
    parser.feed(html_text)
    parser.close()
    parser._flush()
    article = _clean_lines(parser.buffers["article"])
    main = _clean_lines(parser.buffers["main"])
    body = _clean_lines(parser.buffers["body"])
    chosen = body
    for lines in (article, main):
        if _total_len(lines) >= 120:
            chosen = lines
            break
    if not _total_len(chosen):
        chosen = max((article, main, body), key=_total_len)
    h1 = " ".join("".join(parser.h1_parts).split())
    title = " ".join("".join(parser.title_parts).split())
    return {"title": title[:120], "h1": h1[:120], "text": "\n".join(chosen)}


def decode_html(raw: bytes, content_type: str = "") -> str:
    """按 header charset → meta charset → utf-8 → gb18030 依次尝试解码。"""
    candidates: list[str] = []
    m = re.search(r"charset=([A-Za-z0-9_\-]+)", content_type or "", re.I)
    if m:
        candidates.append(m.group(1))
    m2 = _CHARSET_RE.search(raw[:4096])
    if m2:
        candidates.append(m2.group(1).decode("ascii", "ignore"))
    candidates.extend(["utf-8", "gb18030"])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def fetch_timeout() -> float:
    raw = os.environ.get("MEMLAYERS_INGEST_TIMEOUT", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_FETCH_TIMEOUT_S
    except ValueError:
        value = DEFAULT_FETCH_TIMEOUT_S
    return value if value > 0 else DEFAULT_FETCH_TIMEOUT_S


def fetch_url(url: str, *, timeout: float | None = None, opener=None) -> dict:
    """抓取网页并抽正文；任何失败都抛 IngestError（含原因 + 降级建议）。"""
    url = (url or "").strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise IngestError(
            f"链接不合法：只支持 http/https，收到「{url[:80]}」。降级建议：{_HINT_TEXT_ONLY}", 400
        )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
        },
    )
    do_open = opener.open if opener is not None else urllib.request.urlopen
    wait = fetch_timeout() if timeout is None else timeout
    try:
        with do_open(request, timeout=wait) as resp:
            final_url = resp.geturl() or url
            if urllib.parse.urlsplit(final_url).scheme.lower() not in ("http", "https"):
                raise IngestError(
                    f"抓取失败：跳转到了不支持的地址（{final_url[:80]}）。降级建议：{_HINT_TEXT_ONLY}",
                    400,
                )
            raw_ct = resp.headers.get("Content-Type") or ""
            ctype = raw_ct.split(";")[0].strip().lower()
            length = (resp.headers.get("Content-Length") or "").strip()
            if length.isdigit() and int(length) > MAX_FETCH_BYTES:
                raise IngestError(
                    f"抓取失败：网页过大（{int(length)} 字节，上限 {MAX_FETCH_BYTES}）。"
                    f"降级建议：{_HINT_TEXT_ONLY}",
                    400,
                )
            if ctype.startswith(("audio/", "video/")):
                # 响应本身是音视频流：不读正文，交给 M14 媒体流水线
                raise MediaRedirect(final_url or url, ctype)
            raw = resp.read(MAX_FETCH_BYTES + 1)
    except IngestError:
        raise
    except urllib.error.HTTPError as exc:
        raise IngestError(
            f"抓取失败：HTTP {exc.code}。降级建议：{_HINT_FETCH}", 502
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        text = " ".join(str(reason).split())[:200]
        raise IngestError(f"抓取失败：{text}。降级建议：{_HINT_FETCH}", 502) from exc

    if len(raw) > MAX_FETCH_BYTES:
        raise IngestError(
            f"抓取失败：网页超过 {MAX_FETCH_BYTES} 字节上限。降级建议：{_HINT_TEXT_ONLY}", 400
        )
    if (
        ctype.startswith("image/")
        or ctype in ("application/pdf", "application/zip", "application/octet-stream")
    ):
        raise IngestError(
            f"抓取失败：不支持的内容类型「{ctype}」。降级建议：{_HINT_BINARY}", 400
        )
    if ctype and ctype not in ("text/html", "application/xhtml+xml", "text/plain"):
        raise IngestError(
            f"抓取失败：不支持的内容类型「{ctype}」（仅支持 HTML 网页）。降级建议：{_HINT_TEXT_ONLY}",
            400,
        )

    decoded = decode_html(raw, raw_ct)
    if ctype == "text/plain":
        text = "\n".join(line.rstrip() for line in decoded.replace("\r\n", "\n").split("\n")).strip()
        title = ""
    else:
        page = extract_html(decoded)
        text = page["text"]
        title = page["h1"] or page["title"]

    truncated = len(text) > MAX_SOURCE_CHARS
    text = text[:MAX_SOURCE_CHARS]
    if not text.strip():
        raise IngestError(
            f"抓取失败：网页没抽到正文（可能全是脚本/导航）。降级建议：{_HINT_TEXT_ONLY}", 422
        )
    return {
        "url": url,
        "final_url": final_url,
        "content_type": ctype or "text/html",
        "title": html_lib.unescape(title).strip(),
        "text": text,
        "truncated": truncated,
    }


# ---------- 提炼：LLM 或摘录式降级 ----------


def _norm_title(title: str | None) -> str:
    return " ".join((title or "").split())[:60]


def _first_paragraph(text: str, limit: int = 300) -> str:
    """首段：按空行切段落取第一段，折叠空白并截断到 limit。"""
    blocks = [" ".join(b.split()) for b in re.split(r"\n\s*\n", (text or "").strip()) if b.strip()]
    if not blocks:
        return ""
    para = blocks[0]
    return para if len(para) <= limit else para[:limit] + "…"


def _source_line(source: dict) -> str:
    src = source or {}
    if src.get("type") == "url":
        return f"来源：{src.get('final_url') or src.get('url')}"
    if src.get("type") == "media":
        if src.get("url"):
            return f"来源：{src.get('url')}"
        name = src.get("media_file") or "本地媒体文件"
        return f"来源：本地媒体文件（{name}）转录"
    return "来源：用户提供的文本"


def _build_content(points: list[str], source: dict) -> str:
    body = "\n".join(points).strip()
    line = _source_line(source)
    return f"{body}\n\n{line}" if body else line


def _suggest_layer(content: str, title: str | None) -> str:
    """建议层级：复用现有投喂判定规则，异常时保守给 L1。"""
    try:
        return classify(content, title=title).layer
    except Exception:  # 规则异常不能阻断摄入
        return "L1"


def _scrub(text: str, cfg) -> str:
    detail = " ".join(str(text).split())[:200]
    key = getattr(cfg, "api_key", None)
    if key:
        detail = detail.replace(key, "***")
    return detail


def build_refine_messages(title_hint: str | None, source: dict, material: str) -> list[dict]:
    """组装提炼 prompt：给定标题 + 来源 + 素材（截断 6000 字，避免超模型窗口）。"""
    lines = []
    if title_hint:
        lines.append(f"【给定标题】{title_hint}")
    src = source or {}
    if src.get("type") == "url":
        lines.append(f"【来源链接】{src.get('url')}")
    elif src.get("type") == "media":
        if src.get("url"):
            lines.append(f"【来源链接】{src.get('url')}")
        lines.append("【素材类型】音视频自动转录文本（带语音识别误差，保留原意勿编造）")
    else:
        lines.append("【来源】用户提供的文本")
    lines.append("【素材】\n" + (material or "")[:6000])
    lines.append("请只输出 JSON 候选。")
    return [
        {"role": "system", "content": REFINE_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(lines)},
    ]


def _parse_llm_candidate(raw: str) -> dict:
    """解析 LLM 返回的候选 JSON：允许 ``` 代码块包裹；字段不合法抛 ValueError。"""
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("LLM 未返回 JSON 对象")
    data = json.loads(s[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("LLM 返回的 JSON 不是对象")
    raw_points = data.get("points")
    if not isinstance(raw_points, list):
        raise ValueError("LLM JSON 缺少 points 列表")
    points = [" ".join(str(p).split())[:300] for p in raw_points if str(p).strip()]
    points = [p for p in points if p][:8]
    if not points:
        raise ValueError("LLM JSON points 为空")
    title = " ".join(str(data.get("title") or "").split())[:60]
    layer = str(data.get("suggested_layer") or "").strip().upper()
    if layer not in ("L0", "L1", "L2", "L3"):
        layer = None
    return {"title": title, "points": points, "suggested_layer": layer}


def _extractive_draft(
    material: str,
    source: dict,
    title_hint: str | None,
    fallback_title: str | None,
    reason: str,
    detail: str | None,
) -> dict:
    """摘录式降级候选：标题 + 首段 + 来源链接。"""
    para = _first_paragraph(material)
    title = _norm_title(title_hint) or _norm_title(fallback_title) or _norm_title(para) or "未命名"
    points = [para] if para else []
    content = _build_content(points, source)
    return {
        "title": title,
        "points": points,
        "source": dict(source or {}),
        "suggested_layer": _suggest_layer(content, title),
        "content": content,
        "mode": "extractive",
        "degraded": True,
        "degrade_reason": reason,
        "degrade_detail": detail,
    }


def refine_candidate(
    material: str,
    *,
    source: dict,
    title_hint: str | None = None,
    fallback_title: str | None = None,
    llm_config=None,
    llm_caller=None,
) -> dict:
    """把素材提炼成候选：LLM 优先（MEMLAYERS_LLM_* 环境变量），失败/未配置降级摘录式。"""
    material = (material or "").strip()
    cfg = llm_config if llm_config is not None else llm_config_from_env()
    if cfg is None:
        return _extractive_draft(
            material, source, title_hint, fallback_title, "no_llm_config", None
        )

    caller = llm_caller or chat_completion
    messages = build_refine_messages(title_hint, source, material)
    try:
        raw = (caller(cfg, messages) or "").strip()
        if not raw:
            raise ValueError("LLM 返回空内容")
    except Exception as exc:  # 任何调用失败都降级，不让摄入报 500
        return _extractive_draft(
            material, source, title_hint, fallback_title, "llm_error", _scrub(exc, cfg)
        )

    try:
        parsed = _parse_llm_candidate(raw)
    except ValueError as exc:
        return _extractive_draft(
            material, source, title_hint, fallback_title, "llm_parse_error", _scrub(exc, cfg)
        )

    title = (
        _norm_title(title_hint)
        or parsed["title"]
        or _norm_title(fallback_title)
        or "未命名"
    )
    points = parsed["points"]
    content = _build_content(points, source)
    layer = parsed["suggested_layer"] or _suggest_layer(content, title)
    return {
        "title": title,
        "points": points,
        "source": dict(source or {}),
        "suggested_layer": layer,
        "content": content,
        "mode": "llm",
        "degraded": False,
        "degrade_reason": None,
        "degrade_detail": None,
    }


# ---------- 预检：候选与现有库混合检索比对（只标注不拦截） ----------


def _text_overlap(a: str, b: str) -> int:
    """同主题词重合数：复用 dream 的 _keywords（中文二字组 + 英文词）。"""
    return len(_keywords(a or "") & _keywords(b or ""))


def precheck_candidate(
    draft: dict,
    vault: Path,
    *,
    embedder=None,
    today: date | None = None,
    db_path: Path | None = None,
) -> dict:
    """候选与库比对：标注 similar（路径+分数）与 conflict（同主题不同可判定值）。"""
    query = " ".join(
        filter(None, [draft.get("title"), *(draft.get("points") or [])])
    ).strip()[:500]
    result = {
        "ran": False,
        "mode": "hybrid",
        "query": query,
        "similar_min_score": SIMILAR_MIN_SCORE,
        "similar": [],
        "conflicts": [],
        "note": None,
    }
    if not query:
        result["note"] = "候选无标题与要点，跳过预检"
        return result

    db = db_path or index_path()
    try:
        emb = embedder or embedding.make_embedder()
        # 增量刷新索引（按文件 hash 跳过未变篇），保证预检对齐当前沙盒库
        rebuild_index(vault, db_path=db, embedder=emb, today=today)
        res = search_index(db, query, k=SIMILAR_K, mode="hybrid", embedder=emb, today=today)
    except Exception as exc:  # 索引/模型不可用不拦截摄入，只在预检里说明
        detail = " ".join(str(exc).split())[:160]
        result["note"] = (
            f"预检未完成（索引/模型不可用：{detail or type(exc).__name__}）；"
            "仅提示不拦截，approve 前建议人工核对"
        )
        return result

    by_path: dict[str, dict] = {}
    for item in res.get("results") or []:
        score = float(item.get("score") or 0.0)
        if score < SIMILAR_MIN_SCORE:
            continue
        path = item.get("path")
        if not path:
            continue
        if path not in by_path or score > by_path[path]["score"]:
            by_path[path] = {
                "path": path,
                "score": round(score, 6),
                "layer": item.get("layer"),
                "snippet": item.get("snippet"),
            }
    similar = sorted(by_path.values(), key=lambda s: (-s["score"], s["path"]))

    conflicts: list[dict] = []
    cand_values = extract_values(draft.get("content") or "")
    if any(cand_values.get(kind) for kind in KIND_ORDER):
        entries = {e.id: e for e in parse_vault(vault, today=today or date.today())}
        for sim in similar:
            entry = entries.get(sim["path"])
            if entry is None:
                continue
            lib_values = extract_values(entry.content)
            for kind in KIND_ORDER:
                cand_list = cand_values.get(kind) or []
                lib_list = lib_values.get(kind) or []
                if not cand_list or not lib_list:
                    continue
                lib_norms = {v.norm for v in lib_list}
                if {v.norm for v in cand_list} == lib_norms:
                    continue
                new_values = [v.raw for v in cand_list if v.norm not in lib_norms]
                if not new_values:
                    continue
                if _text_overlap(draft.get("content") or "", entry.content) < TOPIC_OVERLAP_MIN:
                    continue
                cand_raw = [v.raw for v in cand_list]
                lib_raw = [v.raw for v in lib_list]
                label = KIND_LABELS[kind]
                conflicts.append(
                    {
                        "path": entry.id,
                        "topic": kind,
                        "candidate_values": cand_raw,
                        "existing_values": lib_raw,
                        "new_values": new_values,
                        "note": (
                            f"同主题不同{label}值：候选 {', '.join(cand_raw)} 与已有 "
                            f"{entry.id}（{', '.join(lib_raw)}）不一致，仅标注不拦截"
                        ),
                    }
                )

    result["ran"] = True
    result["similar"] = similar
    result["conflicts"] = conflicts
    if not similar:
        result["note"] = "未发现相似条目"
    elif conflicts:
        result["note"] = f"发现 {len(similar)} 条相似、{len(conflicts)} 条冲突候选，仅标注不拦截"
    else:
        result["note"] = f"发现 {len(similar)} 条相似，未发现冲突候选"
    return result


# ---------- 建任务：校验输入 → 抓取/下载/转录 → 提炼 → 预检 → 存 pending（媒体失败落 failed） ----------


def _media_mod():
    """延迟导入媒体模块（media 依赖本模块的错误类型，避免循环导入）。"""
    from . import media

    return media


def inbox_dir() -> Path:
    """本地媒体投喂 inbox：media_file 只接受 inbox 内的纯文件名。"""
    raw = os.environ.get("MEMLAYERS_INGEST_INBOX", "").strip()
    if raw:
        return Path(raw).expanduser()
    return ingest_dir() / "inbox"


def resolve_media_file(name: str) -> Path:
    """校验 media_file：纯文件名、音视频后缀、必须在 inbox 目录内（防路径穿越）。"""
    media_mod = _media_mod()
    raw = (name or "").strip()
    if not raw or raw in (".", "..") or any(ch in raw for ch in ("/", "\\", ":", "\x00")):
        raise IngestError(
            f"media_file 只接受文件名（不含路径），请把文件放在 .sandbox/ingest/inbox/ 下。"
            f"降级建议：{_HINT_MANUAL_FEED}",
            400,
        )
    suffix = Path(raw).suffix.lower()
    if suffix not in media_mod.MEDIA_EXTENSIONS:
        raise IngestError(
            f"media_file 不是支持的音视频后缀（{suffix or '无后缀'}）。降级建议：{_HINT_MANUAL_FEED}",
            400,
        )
    root = inbox_dir().resolve()
    target = (root / raw).resolve()
    if target.parent != root:
        raise IngestError(
            f"media_file 越出 inbox 目录。降级建议：{_HINT_MANUAL_FEED}",
            400,
        )
    if not target.is_file():
        raise IngestError(
            f"media_file 不存在：{raw}（请先把文件放进 .sandbox/ingest/inbox/）。"
            f"降级建议：{_HINT_MANUAL_FEED}",
            400,
        )
    return target


def _timed_stage(name: str, status: str, started: float | None, detail: str | None = None) -> dict:
    duration_ms = None
    if started is not None:
        duration_ms = int(round((time.monotonic() - started) * 1000))
    return {"name": name, "status": status, "duration_ms": duration_ms, "detail": detail}


def _duration_ms(started: float | None) -> int | None:
    if started is None:
        return None
    return int(round((time.monotonic() - started) * 1000))


class _StageProgress:
    """把阶段进度实时写进任务 JSON（running 占位 → done/failed/skipped），供 GET /ingest/{id} 轮询。"""

    def __init__(self, task: dict):
        self.task = task

    def _persist(self) -> None:
        self.task["updated_at"] = now_iso()
        save_task(self.task)

    def _running_entry(self, name: str) -> dict:
        for st in reversed(self.task.get("stages") or []):
            if st.get("name") == name and st.get("status") == "running":
                return st
        entry = {"name": name, "status": "running", "duration_ms": None, "detail": None}
        self.task.setdefault("stages", []).append(entry)
        return entry

    def start(self, name: str, detail: str | None = None) -> None:
        entry = self._running_entry(name)
        if detail is not None:
            entry["detail"] = detail
        self.task["current_stage"] = name
        self._persist()

    def complete(
        self, name: str, status: str, duration_ms: int | None, detail: str | None = None
    ) -> None:
        entry = self._running_entry(name)
        entry["status"] = status
        entry["duration_ms"] = duration_ms
        entry["detail"] = detail
        if self.task.get("current_stage") == name:
            self.task["current_stage"] = None
        self._persist()

    def on_stage(self, event: dict) -> None:
        """接收 media.run_media_pipeline 的阶段事件（stage_start / stage_end）。"""
        kind = event.get("type")
        if kind == "stage_start":
            self.start(event["name"])
        elif kind == "stage_end":
            self.complete(
                event["name"],
                event.get("status") or "done",
                event.get("duration_ms"),
                event.get("detail"),
            )


def _mark_failed_task(
    task: dict,
    *,
    stage: str | None,
    code: str,
    message: str,
    hint: str | None,
    started: float,
    append_stage: bool = False,
) -> dict:
    """后台任务失败留档：status=failed + error(stage/code/message/hint) + 阶段标 failed。"""
    stage_name = stage or task.get("current_stage") or "media"
    stages = task.setdefault("stages", [])
    running = next((s for s in reversed(stages) if s.get("status") == "running"), None)
    has_failed = any(s.get("status") == "failed" for s in stages)
    if running is not None:
        running["status"] = "failed"
        running["detail"] = running.get("detail") or message
    if append_stage or (not has_failed and running is None):
        stages.append(
            {"name": stage_name, "status": "failed", "duration_ms": None, "detail": message}
        )
    task["status"] = "failed"
    task["execution"] = "async"
    task["current_stage"] = None
    task["error"] = {"stage": stage_name, "code": code, "message": message, "hint": hint}
    task["updated_at"] = now_iso()
    task["duration_ms"] = _duration_ms(started)
    save_task(task)
    return task


def _run_media_task(
    task: dict,
    *,
    media_url: str | None,
    source_file: Path | None,
    task_id: str,
    started: float,
    title_norm: str,
    vault_dir: Path,
    llm_config=None,
    llm_caller=None,
    embedder=None,
    today: date | None = None,
    downloader=None,
    audio_extractor=None,
    transcriber=None,
    asr_params: dict | None = None,
) -> None:
    """后台线程主体：媒体流水线 → 空转录检查 → 提炼 → 预检 → running 转 pending / failed。"""
    media_mod = _media_mod()
    progress = _StageProgress(task)
    try:
        try:
            media_result = media_mod.run_media_pipeline(
                task_id=task_id,
                ingest_root=ingest_dir(),
                url=media_url,
                source_file=source_file,
                downloader=downloader,
                audio_extractor=audio_extractor,
                transcriber=transcriber,
                asr_params=asr_params,
                on_stage=progress.on_stage,
            )
        except media_mod.MediaError as exc:
            # 流水线已把失败阶段写进 stages（error 字段带明确 stage/code/hint）
            _mark_failed_task(
                task,
                stage=exc.stage,
                code=exc.code,
                message=exc.message,
                hint=exc.hint,
                started=started,
            )
            return

        material = media_result["material"]
        media_info = media_result["media"]
        dl = media_info.get("download") or {}
        asr = media_info.get("asr") or {}
        if not material.strip():
            message = "语音转写失败：未识别到任何语音文本（静音或无人声）"
            _mark_failed_task(
                task,
                stage="transcribe",
                code="empty_transcript",
                message=message,
                hint=media_mod.HINT_MANUAL_FEED,
                started=started,
                append_stage=True,
            )
            return

        source = {
            "type": "media",
            "url": media_url,
            "media_file": Path(source_file).name if source_file else None,
            "media_title": dl.get("title") or None,
            "duration_s": dl.get("duration_s") or asr.get("audio_duration_s"),
            "asr_model": asr.get("model"),
            "truncated": bool(asr.get("text_truncated")),
        }
        fallback_title = dl.get("title") or (Path(source_file).stem if source_file else None)
        raw_chars = asr.get("chars") or len(material)

        refine_started = time.monotonic()
        progress.start("refine")
        draft = refine_candidate(
            material,
            source=source,
            title_hint=title_norm or None,
            fallback_title=fallback_title,
            llm_config=llm_config,
            llm_caller=llm_caller,
        )
        progress.complete("refine", "done", _duration_ms(refine_started), f"mode={draft['mode']}")

        precheck_started = time.monotonic()
        progress.start("precheck")
        precheck = precheck_candidate(draft, vault_dir, embedder=embedder, today=today)
        progress.complete("precheck", "done", _duration_ms(precheck_started), precheck.get("note"))

        task.update(
            {
                "status": "pending",
                "execution": "async",
                "current_stage": None,
                "updated_at": now_iso(),
                "title": draft["title"],
                "source": source,
                "input": {
                    "title": title_norm or None,
                    "source_chars": raw_chars,
                    "source_excerpt": material[:2000],
                },
                "media": media_info,
                "error": None,
                "duration_ms": _duration_ms(started),
                "draft": draft,
                "precheck": precheck,
                "approval": None,
                "discard": None,
            }
        )
        save_task(task)
    except Exception as exc:  # 兜底：任何未预料异常都要落 failed，不能把任务留在 running
        if task.get("status") == "running":
            message = f"摄入后台执行失败：{type(exc).__name__}: {str(exc)[:200]}"
            _mark_failed_task(
                task,
                stage=task.get("current_stage"),
                code="internal_error",
                message=message,
                hint=_HINT_MANUAL_FEED,
                started=started,
            )


def _media_thread_main(task: dict, **kwargs) -> None:
    """后台线程入口：跑完（成功或失败）始终移除线程登记，避免误判为活跃。"""
    try:
        _run_media_task(task, **kwargs)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_THREADS.pop(task.get("id"), None)


def _as_input_str(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def create_ingest(
    *,
    text: str | None = None,
    url: str | None = None,
    media_file: str | None = None,
    title: str | None = None,
    vault: Path | None = None,
    llm_config=None,
    llm_caller=None,
    embedder=None,
    today: date | None = None,
    downloader=None,
    audio_extractor=None,
    transcriber=None,
    asr_params: dict | None = None,
) -> dict:
    """建摄入任务：文本/网页档同步完成（execution=sync，status=pending）；音视频档异步
    （execution=async，立即返回 status=running + current_stage，后台线程跑完转 pending/failed）。
    任何档位都默认不落盘记忆库。"""
    text_val = _as_input_str(text)
    url_val = _as_input_str(url)
    file_val = _as_input_str(media_file)
    provided = sum(1 for v in (text_val, url_val, file_val) if v)
    if provided > 1:
        raise IngestError("url、text、media_file 只能提供一个（二选一）", 400)
    if provided == 0:
        raise IngestError("url、text、media_file 至少提供一个", 400)

    title_norm = _norm_title(title)
    task_id = new_task_id()
    created_at = now_iso()
    total_started = time.monotonic()
    stages: list[dict] = []
    media_info: dict | None = None
    source_file: Path | None = None
    material = ""
    source: dict = {}
    fallback_title: str | None = None
    raw_chars = 0

    def _start_media_async(
        media_url_val: str | None, source_file_val: Path | None, base_stages: list[dict]
    ) -> dict:
        """建 running 任务 → 登记后台线程 → 保存初始 JSON → 启动线程 → 返回快照（立即返回）。"""
        first_stage = "download"
        task = {
            "id": task_id,
            "status": "running",
            "execution": "async",
            "current_stage": first_stage,
            "worker_pid": os.getpid(),
            "created_at": created_at,
            "updated_at": now_iso(),
            "title": title_norm or None,
            "source": {
                "type": "media",
                "url": media_url_val,
                "media_file": Path(source_file_val).name if source_file_val else None,
            },
            "input": {"title": title_norm or None, "source_chars": 0, "source_excerpt": ""},
            "media": None,
            "stages": list(base_stages)
            + [{"name": first_stage, "status": "running", "duration_ms": None, "detail": None}],
            "error": None,
            "duration_ms": None,
            "draft": None,
            "precheck": None,
            "approval": None,
            "discard": None,
        }
        vault_dir = vault if vault is not None else ensure_sandbox()
        thread = threading.Thread(
            target=_media_thread_main,
            args=(task,),
            kwargs={
                "media_url": media_url_val,
                "source_file": source_file_val,
                "task_id": task_id,
                "started": total_started,
                "title_norm": title_norm,
                "vault_dir": vault_dir,
                "llm_config": llm_config,
                "llm_caller": llm_caller,
                "embedder": embedder,
                "today": today,
                "downloader": downloader,
                "audio_extractor": audio_extractor,
                "transcriber": transcriber,
                "asr_params": asr_params,
            },
            name=f"memlayers-ingest-{task_id}",
            daemon=True,
        )
        # 先登记线程再写初始 JSON：并发 GET 看到 running 时不会把刚开始的任务误判为丢失
        with _ACTIVE_LOCK:
            _ACTIVE_THREADS[task_id] = thread
        save_task(task)
        snapshot = copy.deepcopy(task)
        try:
            thread.start()
        except Exception:
            with _ACTIVE_LOCK:
                _ACTIVE_THREADS.pop(task_id, None)
            raise
        return snapshot

    if file_val:
        source_file = resolve_media_file(file_val)
        return _start_media_async(None, source_file, [])
    if url_val:
        media_mod = _media_mod()
        if media_mod.is_media_url(url_val):
            return _start_media_async(url_val, None, [])
        started = time.monotonic()
        try:
            page = fetch_url(url_val)
        except MediaRedirect as exc:
            # 响应是音视频流：不读正文，转媒体流水线（异步执行）
            stage = _timed_stage("fetch", "media_detected", started, exc.content_type or None)
            return _start_media_async(exc.url, None, [stage])
        stages.append(
            _timed_stage(
                "fetch", "done", started, f"{page['content_type']}，{len(page['text'])} 字"
            )
        )
        material = page["text"]
        source = {
            "type": "url",
            "url": url_val,
            "final_url": page["final_url"],
            "content_type": page["content_type"],
            "page_title": page["title"] or None,
            "truncated": page["truncated"],
        }
        fallback_title = page["title"] or None
        raw_chars = len(material)
    else:
        material = text_val[:MAX_SOURCE_CHARS]
        raw_chars = len(text_val)
        source = {
            "type": "text",
            "url": None,
            "truncated": raw_chars > MAX_SOURCE_CHARS,
        }

    # 文本/网页档：同步提炼 + 预检（execution=sync，行为与旧版一致）
    started = time.monotonic()
    draft = refine_candidate(
        material,
        source=source,
        title_hint=title_norm or None,
        fallback_title=fallback_title,
        llm_config=llm_config,
        llm_caller=llm_caller,
    )
    stages.append(_timed_stage("refine", "done", started, f"mode={draft['mode']}"))

    vault_dir = vault if vault is not None else ensure_sandbox()
    started = time.monotonic()
    precheck = precheck_candidate(draft, vault_dir, embedder=embedder, today=today)
    stages.append(_timed_stage("precheck", "done", started, precheck.get("note")))

    now = now_iso()
    task = {
        "id": task_id,
        "status": "pending",
        "execution": "sync",  # 文本/网页档同步执行；音视频档 execution=async
        "current_stage": None,
        "created_at": created_at,
        "updated_at": now,
        "title": draft["title"],
        "source": source,
        "input": {
            "title": title_norm or None,
            "source_chars": raw_chars,
            "source_excerpt": material[:2000],
        },
        "media": media_info,
        "stages": stages,
        "error": None,
        "duration_ms": int(round((time.monotonic() - total_started) * 1000)),
        "draft": draft,
        "precheck": precheck,
        "approval": None,
        "discard": None,
    }
    save_task(task)
    return task
