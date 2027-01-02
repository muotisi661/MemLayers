"""M6 索引建库：单文件 SQLite，向量路 sqlite-vec + 关键词路 FTS5。

口径（M6 设计文档 §3）：
- 向量路 vec0 虚拟表（维度随 embedder，默认 512），关键词路 FTS5 unicode61 +
  CJK bigram 预切分；
- 两路同库同事务写入；
- 索引文件默认落沙盒目录同级（.sandbox/index.sqlite，已被 .gitignore 覆盖），
  可用 MEMLAYERS_INDEX_PATH 覆盖；
- 元数据表记录 embedding 模型名与维度；
- 增量更新按文件 sha256 只重算变更/新增篇，已移除篇的 chunk 一并删除；
  模型/维度/schema 不一致或索引损坏时自动全量重建。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .chunker import CHUNK_MAX_CHARS, CHUNK_OVERLAP, Chunk, chunk_entry, file_hash
from .dream import (
    SEMANTIC_PROFILE_VERSION,
    build_semantic_profile,
    semantic_profile_to_dict,
)
from .embedding import Embedder, FastEmbedder
from .parser import (
    SKIP_DIR_NAMES,
    SKIP_FILE_NAMES,
    Freshness,
    MemoryEntry,
    layer_of,
    parse_entry,
    parse_vault,
)
from .sandbox import sandbox_dir
from .tokenize import fts_text

SCHEMA_VERSION = "1"

# 语义画像表结构（与 schema 版本解耦：旧索引缺表时可按需补建/回填，不强制全量重建）
_PROFILE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS semantic_profiles (
    path TEXT PRIMARY KEY,
    layer TEXT NOT NULL,
    verified TEXT,
    title TEXT NOT NULL,
    title_tokens TEXT NOT NULL,
    keywords TEXT NOT NULL,
    keys TEXT NOT NULL,
    neg TEXT NOT NULL,
    aff TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""
_PROFILE_COLUMNS = (
    "path, layer, verified, title, title_tokens, keywords, keys, neg, aff, "
    "profile_version, updated_at"
)
_PROFILE_PLACEHOLDERS = ", ".join("?" * 11)

# 建库/增量重建串行化：同一进程内并发 rebuild 不交叉写同一个索引文件
_REBUILD_LOCK = threading.Lock()


def index_path() -> Path:
    """索引文件路径：默认 .sandbox/index.sqlite（与沙盒 vault 同级，reset 不误删）。"""
    raw = os.environ.get("MEMLAYERS_INDEX_PATH")
    if raw:
        return Path(raw).expanduser()
    return sandbox_dir().parent / "index.sqlite"


def connect(db_path: Path) -> sqlite3.Connection:
    """打开索引库并加载 sqlite-vec 扩展。"""
    import sqlite_vec

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _create_schema(conn: sqlite3.Connection, dim: int) -> None:
    conn.executescript(
        f"""
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE files (
            path TEXT PRIMARY KEY,
            file_hash TEXT NOT NULL,
            chunk_count INTEGER NOT NULL,
            indexed_at TEXT NOT NULL
        );
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL,
            title_chain TEXT NOT NULL,
            text TEXT NOT NULL,
            layer TEXT NOT NULL,
            verified TEXT,
            tags TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            ordinal INTEGER NOT NULL
        );
        {_PROFILE_TABLE_SQL.strip()};
        CREATE INDEX idx_chunks_path ON chunks(path);
        CREATE VIRTUAL TABLE chunks_fts USING fts5(tokens, tokenize='unicode61');
        CREATE VIRTUAL TABLE vec_chunks USING vec0(
            embedding float[{dim}] distance_metric=cosine
        );
        """
    )


@dataclass
class BuildResult:
    """一次全量建库的真实产出统计。"""

    db_path: Path
    chunk_count: int
    file_count: int
    elapsed_s: float
    index_bytes: int
    embedding_model: str
    embedding_dim: int


@dataclass
class RebuildResult:
    """一次（增量或全量）重建的真实产出统计。"""

    db_path: Path
    chunk_count: int  # 重建后索引内 chunk 总数
    file_count: int  # 当前 vault 条目（文件）总数
    rebuilt_chunks: int  # 本次重新切分 + 向量化的 chunk 数
    rebuilt_files: int  # 本次重算的文件数
    skipped_files: int  # 按文件 hash 命中、增量跳过的文件数
    removed_files: int  # 已从 vault 删除并从索引清掉的文件数
    elapsed_s: float
    index_bytes: int
    embedding_model: str
    embedding_dim: int
    full_rebuild: bool
    changed_paths: list[str] = field(default_factory=list)
    removed_paths: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        """接口返回体（不暴露本地绝对路径）。"""
        return {
            "chunk_count": self.chunk_count,
            "file_count": self.file_count,
            "rebuilt_chunks": self.rebuilt_chunks,
            "rebuilt_files": self.rebuilt_files,
            "skipped_files": self.skipped_files,
            "removed_files": self.removed_files,
            "elapsed_s": round(self.elapsed_s, 3),
            "elapsed_ms": round(self.elapsed_s * 1000, 1),
            "index_bytes": self.index_bytes,
            "embedding_model": self.embedding_model,
            "embedding_dim": self.embedding_dim,
            "full_rebuild": self.full_rebuild,
            "changed_paths": list(self.changed_paths),
            "removed_paths": list(self.removed_paths),
        }


def _profile_row(entry: MemoryEntry, chunks: list[Chunk], now: str) -> tuple:
    """单篇语义画像落库行；正文/标题口径与检索时从 chunk 重建的条目一致。"""
    title = chunks[0].title_chain[0] if chunks and chunks[0].title_chain else entry.path
    joined = "\n".join(c.text for c in chunks)
    profile_entry = MemoryEntry(
        id=entry.path,
        layer=entry.layer,
        path=entry.path,
        title=title,
        tags=list(entry.tags),
        verified=entry.verified,
        content=joined,
    )
    payload = semantic_profile_to_dict(build_semantic_profile(profile_entry))
    return (
        entry.path,
        entry.layer.value,
        entry.verified.isoformat() if entry.verified else None,
        title,
        # 词表按行拼接（词本身不含换行）：读取端 split 比 JSON 解析省时，查询热路径更快
        "\n".join(payload["title_tokens"]),
        "\n".join(payload["keywords"]),
        "\n".join(payload["keys"]),
        json.dumps(payload["neg"], ensure_ascii=False),
        json.dumps(payload["aff"], ensure_ascii=False),
        SEMANTIC_PROFILE_VERSION,
        now,
    )


def _insert_profiles(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """写入/覆盖语义画像行（调用方负责事务）。"""
    if not rows:
        return
    conn.executemany(
        f"INSERT OR REPLACE INTO semantic_profiles({_PROFILE_COLUMNS})"
        f" VALUES ({_PROFILE_PLACEHOLDERS})",
        rows,
    )


def _insert_chunks(conn: sqlite3.Connection, chunks: list[Chunk], vectors: list[list[float]]) -> None:
    """把 chunk 正文同时写入 chunks / chunks_fts / vec_chunks（调用方负责事务）。"""
    import sqlite_vec

    for chunk, vec in zip(chunks, vectors):
        cur = conn.execute(
            "INSERT INTO chunks(path, title_chain, text, layer, verified, tags, file_hash, ordinal)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                chunk.path,
                json.dumps(chunk.title_chain, ensure_ascii=False),
                chunk.text,
                chunk.layer,
                chunk.verified,
                json.dumps(chunk.tags, ensure_ascii=False),
                chunk.file_hash,
                chunk.ordinal,
            ),
        )
        chunk_id = cur.lastrowid
        conn.execute(
            "INSERT INTO chunks_fts(rowid, tokens) VALUES (?, ?)",
            (chunk_id, fts_text(chunk.text)),
        )
        conn.execute(
            "INSERT INTO vec_chunks(rowid, embedding) VALUES (?, ?)",
            (chunk_id, sqlite_vec.serialize_float32(vec)),
        )


def build_index(
    vault_root: Path,
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
) -> BuildResult:
    """全量切分给 vault 建索引：单文件 SQLite，chunks/FTS/vec 同一事务写入。"""
    root = Path(vault_root)
    db = Path(db_path) if db_path is not None else index_path()
    embedder = embedder or FastEmbedder()
    today = today or date.today()

    t0 = time.perf_counter()
    entries = parse_vault(root, today=today)

    chunks: list[Chunk] = []
    chunks_by_path: dict[str, list[Chunk]] = {}
    per_file: dict[str, tuple[str, int]] = {}
    for entry in entries:
        src = root / entry.path
        try:
            digest = file_hash(src)
        except OSError:
            digest = ""
        entry_chunks = chunk_entry(entry, digest)
        chunks.extend(entry_chunks)
        chunks_by_path[entry.path] = entry_chunks
        per_file[entry.path] = (digest, len(entry_chunks))

    vectors = embedder.embed([c.text for c in chunks]) if chunks else []
    if len(vectors) != len(chunks):
        raise ValueError(f"向量条数不符：{len(vectors)} != {len(chunks)}")

    if db.exists():
        db.unlink()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _create_schema(conn, embedder.dim)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for path, (digest, count) in sorted(per_file.items()):
            conn.execute(
                "INSERT INTO files(path, file_hash, chunk_count, indexed_at) VALUES (?, ?, ?, ?)",
                (path, digest, count, now),
            )
        _insert_chunks(conn, chunks, vectors)
        _insert_profiles(
            conn,
            [_profile_row(entry, chunks_by_path[entry.path], now) for entry in entries],
        )
        meta = {
            "schema_version": SCHEMA_VERSION,
            "embedding_model": embedder.model_name,
            "embedding_dim": str(embedder.dim),
            "built_at": now,
            "chunk_max_chars": str(CHUNK_MAX_CHARS),
            "chunk_overlap": str(CHUNK_OVERLAP),
            "keyword_tokenizer": "unicode61+cjk-bigram",
            "semantic_profile_version": SEMANTIC_PROFILE_VERSION,
        }
        conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", list(meta.items()))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    elapsed = time.perf_counter() - t0
    return BuildResult(
        db_path=db,
        chunk_count=len(chunks),
        file_count=len(entries),
        elapsed_s=elapsed,
        index_bytes=db.stat().st_size,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
    )


def _index_compatible(db: Path, embedder: Embedder) -> bool:
    """已有索引能否增量复用：schema 版本、embedding 模型名、维度三者都一致且可读。"""
    if not db.is_file():
        return False
    try:
        conn = connect(db)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            conn.execute("SELECT id FROM chunks LIMIT 1").fetchall()
        finally:
            conn.close()
    except Exception:
        return False
    return (
        meta.get("schema_version") == SCHEMA_VERSION
        and meta.get("embedding_model") == embedder.model_name
        and meta.get("embedding_dim") == str(embedder.dim)
    )


def _digest_of(path: Path) -> str:
    """文件 sha256；读取失败记空串（与全量建库口径一致）。"""
    try:
        return file_hash(path)
    except OSError:
        return ""


def _parse_target_paths(
    root: Path, rel_paths: list[str], today: date
) -> dict[str, tuple[MemoryEntry, str]]:
    """只解析指定相对路径（单文件增量用，不扫全库）；不存在/不合规路径视为已移除。"""
    out: dict[str, tuple[MemoryEntry, str]] = {}
    root_res = root.resolve()
    for raw in rel_paths:
        rel = str(raw).strip().replace("\\", "/")
        parts = Path(rel).parts
        if not rel or rel.startswith("/") or ".." in parts or not rel.lower().endswith(".md"):
            continue
        if any(part in SKIP_DIR_NAMES for part in parts) or parts[-1].lower() in SKIP_FILE_NAMES:
            continue
        src = (root_res / rel).resolve()
        if root_res not in src.parents or not src.is_file():
            continue
        try:
            entry = parse_entry(src, root_res, today=today)
        except Exception as exc:  # 单文件失败不中断增量更新（与 parse_vault 同口径）
            entry = MemoryEntry(
                id=Path(rel).as_posix(),
                layer=layer_of(Path(rel)),
                path=Path(rel).as_posix(),
                title=Path(rel).stem,
                freshness=Freshness.MISSING,
                warnings=[f"读取失败：{exc}"],
            )
        out[entry.path] = (entry, _digest_of(src))
    return out


def rebuild_index(
    vault_root: Path,
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
    paths: list[str] | None = None,
) -> RebuildResult:
    """增量建索引（串行化）：按文件 sha256 只重算变更/新增篇；不可复用索引时全量重建。

    paths 给出时只检查/重算这些相对路径（单文件增量），其余文件不动；None 为全库增量。
    """
    with _REBUILD_LOCK:
        return _rebuild_locked(vault_root, db_path, embedder, today, only_paths=paths)


def update_index_files(
    vault_root: Path,
    rel_paths: list[str],
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
) -> RebuildResult:
    """单文件/少量文件增量更新：只重算指定路径的 chunk、向量与语义画像。"""
    return rebuild_index(
        vault_root, db_path=db_path, embedder=embedder, today=today, paths=list(rel_paths)
    )


def _rebuild_locked(
    vault_root: Path,
    db_path: Path | None,
    embedder: Embedder | None,
    today: date | None,
    only_paths: list[str] | None = None,
) -> RebuildResult:
    root = Path(vault_root)
    db = Path(db_path) if db_path is not None else index_path()
    embedder = embedder or FastEmbedder()
    today = today or date.today()
    t0 = time.perf_counter()

    # 索引不存在 / 模型或维度变了 / 损坏：走全量重建（build_index 会删旧库）
    if not _index_compatible(db, embedder):
        build = build_index(root, db_path=db, embedder=embedder, today=today)
        return RebuildResult(
            db_path=db,
            chunk_count=build.chunk_count,
            file_count=build.file_count,
            rebuilt_chunks=build.chunk_count,
            rebuilt_files=build.file_count,
            skipped_files=0,
            removed_files=0,
            elapsed_s=time.perf_counter() - t0,
            index_bytes=build.index_bytes,
            embedding_model=embedder.model_name,
            embedding_dim=embedder.dim,
            full_rebuild=True,
            changed_paths=list(only_paths) if only_paths else [],
        )

    target_paths: list[str] | None = None
    if only_paths is not None:
        target_paths = sorted(
            {str(p).strip().replace("\\", "/") for p in only_paths if str(p).strip()}
        )

    if target_paths is None:
        entries = parse_vault(root, today=today)
        current: dict[str, tuple[MemoryEntry, str]] = {}
        for entry in entries:
            current[entry.path] = (entry, _digest_of(root / entry.path))
    else:
        current = _parse_target_paths(root, target_paths, today)

    conn = connect(db)
    try:
        # 旧索引可能没有画像表：按需补建，随后在增量段回填缺失/过期画像
        conn.execute(_PROFILE_TABLE_SQL)
        stored_all = dict(conn.execute("SELECT path, file_hash FROM files").fetchall())
        if target_paths is None:
            stored = stored_all
        else:
            target_set = set(target_paths)
            stored = {p: h for p, h in stored_all.items() if p in target_set}
        removed_paths = sorted(p for p in stored if p not in current)
        changed_paths = sorted(p for p, (_, digest) in current.items() if stored.get(p) != digest)
        skipped_files = len(current) - len(changed_paths)
        total_files = len(stored_all) - len(removed_paths)
        stored_profiles = {
            path: version
            for path, version in conn.execute(
                "SELECT path, profile_version FROM semantic_profiles"
            ).fetchall()
        }
        stale_profile_paths = sorted(
            p for p in current if stored_profiles.get(p) != SEMANTIC_PROFILE_VERSION
        )

        if not changed_paths and not removed_paths and not stale_profile_paths:
            total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            return RebuildResult(
                db_path=db,
                chunk_count=total_chunks,
                file_count=total_files,
                rebuilt_chunks=0,
                rebuilt_files=0,
                skipped_files=skipped_files,
                removed_files=0,
                elapsed_s=time.perf_counter() - t0,
                index_bytes=db.stat().st_size,
                embedding_model=embedder.model_name,
                embedding_dim=embedder.dim,
                full_rebuild=False,
            )

        # 只对变更/新增篇切分 + 向量化；未变更篇不重算 embedding
        new_chunks: list[Chunk] = []
        chunks_by_path: dict[str, list[Chunk]] = {}
        per_file: dict[str, int] = {}
        for path in changed_paths:
            entry, digest = current[path]
            entry_chunks = chunk_entry(entry, digest)
            new_chunks.extend(entry_chunks)
            chunks_by_path[path] = entry_chunks
            per_file[path] = len(entry_chunks)

        # 未变更但画像缺失/版本过期的旧索引条目：只重算画像，不重算向量
        changed_set = set(changed_paths)
        backfill_paths = [p for p in stale_profile_paths if p not in changed_set]
        for path in backfill_paths:
            entry, digest = current[path]
            chunks_by_path[path] = chunk_entry(entry, digest)

        vectors = embedder.embed([c.text for c in new_chunks]) if new_chunks else []
        if len(vectors) != len(new_chunks):
            raise ValueError(f"向量条数不符：{len(vectors)} != {len(new_chunks)}")

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        profile_rows = [
            _profile_row(current[path][0], chunks_by_path[path], now)
            for path in changed_paths + backfill_paths
        ]
        conn.execute("BEGIN IMMEDIATE")
        try:
            for path in changed_paths + removed_paths:
                old_ids = [
                    r[0] for r in conn.execute("SELECT id FROM chunks WHERE path = ?", (path,)).fetchall()
                ]
                for cid in old_ids:
                    conn.execute("DELETE FROM chunks_fts WHERE rowid = ?", (cid,))
                    conn.execute("DELETE FROM vec_chunks WHERE rowid = ?", (cid,))
                conn.execute("DELETE FROM chunks WHERE path = ?", (path,))
                conn.execute("DELETE FROM files WHERE path = ?", (path,))
                conn.execute("DELETE FROM semantic_profiles WHERE path = ?", (path,))
            for path in changed_paths:
                conn.execute(
                    "INSERT INTO files(path, file_hash, chunk_count, indexed_at) VALUES (?, ?, ?, ?)",
                    (path, current[path][1], per_file[path], now),
                )
            _insert_chunks(conn, new_chunks, vectors)
            _insert_profiles(conn, profile_rows)
            conn.execute("UPDATE meta SET value = ? WHERE key = 'built_at'", (now,))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('semantic_profile_version', ?)",
                (SEMANTIC_PROFILE_VERSION,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    finally:
        conn.close()

    return RebuildResult(
        db_path=db,
        chunk_count=total_chunks,
        file_count=total_files,
        rebuilt_chunks=len(new_chunks),
        rebuilt_files=len(changed_paths),
        skipped_files=skipped_files,
        removed_files=len(removed_paths),
        elapsed_s=time.perf_counter() - t0,
        index_bytes=db.stat().st_size,
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        full_rebuild=False,
        changed_paths=list(changed_paths),
        removed_paths=list(removed_paths),
    )


def read_meta(db_path: Path) -> dict[str, str]:
    """读索引元数据表（模型名、维度、schema 版本等）。"""
    conn = connect(db_path)
    try:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return dict(rows)
    finally:
        conn.close()


# ---------- 写后索引自动增量同步：dirty 标记与检索前兜底 ----------


def _default_embedder() -> Embedder:
    """延迟取默认 embedder（调用时读 backend.embedding.make_embedder，测试可覆盖）。"""
    from .embedding import make_embedder

    return make_embedder()


def dirty_marker_path(db_path: Path) -> Path:
    """dirty 标记文件：与索引文件同级（<index>.dirty），reset/重写索引都不会误碰。"""
    return Path(db_path).with_name(Path(db_path).name + ".dirty")


def read_dirty_marker(db_path: Path) -> dict | None:
    """读取 dirty 标记（不存在/损坏返回 None）。"""
    marker = dirty_marker_path(db_path)
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["paths"] = [str(p) for p in data.get("paths") or [] if str(p).strip()]
    return data


def _write_dirty_marker(db_path: Path, payload: dict) -> None:
    marker = dirty_marker_path(db_path)
    marker.parent.mkdir(parents=True, exist_ok=True)
    tmp = marker.with_name(marker.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, marker)


def mark_dirty(db_path: Path, paths: list[str], error: str) -> dict:
    """标记索引 dirty：合并已有待刷新路径，原子写标记文件。"""
    existing = read_dirty_marker(db_path) or {}
    merged = sorted(set(existing.get("paths") or []) | {str(p).strip() for p in paths if str(p).strip()})
    payload = {
        "paths": merged,
        "error": error,
        "marked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _write_dirty_marker(db_path, payload)
    return payload


def clear_dirty_marker(db_path: Path, synced_paths: list[str] | None = None) -> None:
    """清除 dirty 标记：synced_paths 为 None 全清，否则只移除已同步路径、保留其余待刷新路径。"""
    marker = dirty_marker_path(db_path)
    if synced_paths is None:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        return
    existing = read_dirty_marker(db_path)
    if not existing:
        return
    remaining = sorted(
        set(existing.get("paths") or []) - {str(p).strip() for p in synced_paths}
    )
    if not remaining:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        return
    _write_dirty_marker(db_path, {**existing, "paths": remaining})


def sync_index_paths(
    vault_root: Path,
    rel_paths: list[str],
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
) -> dict:
    """写路径完成后对受影响文件做增量索引同步（复用增量逻辑与语义画像）。

    - 索引尚未建立时跳过（写操作只落沙盒，不顺手全量建库）；
    - 失败不回滚写入：把受影响路径写入 dirty 标记，返回 status=dirty + error，
      待下次检索前 refresh_if_dirty 自动重试。
    """
    db = Path(db_path) if db_path is not None else index_path()
    paths = sorted({str(p).strip() for p in rel_paths if str(p).strip()})
    base = {"paths": paths}
    if not paths:
        return {**base, "status": "skipped", "detail": "无受影响文件"}
    if not db.is_file():
        return {
            **base,
            "status": "skipped",
            "detail": "索引尚未建立（未自动建库，POST /index/rebuild 可建库）",
        }
    try:
        emb = embedder if embedder is not None else _default_embedder()
        result = update_index_files(vault_root, paths, db_path=db, embedder=emb, today=today)
    except Exception as exc:  # 任何增量失败都不影响已落盘写入
        error = f"{type(exc).__name__}: {exc}"
        mark_dirty(db, paths, error)
        return {
            **base,
            "status": "dirty",
            "error": error,
            "detail": "写入已保留；索引已标记 dirty，下次检索前会自动重试增量刷新",
        }
    clear_dirty_marker(db, synced_paths=paths)
    payload = result.as_dict()
    payload.update(base)
    payload["status"] = "updated"
    return payload


def refresh_if_dirty(
    vault_root: Path,
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
) -> dict | None:
    """检索前兜底：存在 dirty 标记时按标记路径增量刷新索引，成功后清除标记。"""
    db = Path(db_path) if db_path is not None else index_path()
    marker = read_dirty_marker(db)
    if not marker:
        return None
    paths = marker.get("paths") or []
    try:
        emb = embedder if embedder is not None else _default_embedder()
        if paths:
            result = update_index_files(vault_root, paths, db_path=db, embedder=emb, today=today)
        else:
            result = rebuild_index(vault_root, db_path=db, embedder=emb, today=today)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        mark_dirty(db, paths, error)
        raise ValueError(
            f"索引处于 dirty（上次写入后增量更新失败）且自动刷新仍失败：{error}；"
            "请修复后调用 POST /index/rebuild"
        ) from exc
    clear_dirty_marker(db)
    payload = result.as_dict()
    payload["refreshed"] = True
    payload["paths"] = paths
    return payload
