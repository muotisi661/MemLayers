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
from .parser import MemoryEntry, parse_vault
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


def rebuild_index(
    vault_root: Path,
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
) -> RebuildResult:
    """增量建索引（串行化）：按文件 sha256 只重算变更/新增篇；不可复用索引时全量重建。"""
    with _REBUILD_LOCK:
        return _rebuild_locked(vault_root, db_path, embedder, today)


def _rebuild_locked(
    vault_root: Path,
    db_path: Path | None,
    embedder: Embedder | None,
    today: date | None,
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
        )

    entries = parse_vault(root, today=today)
    current: dict[str, tuple[MemoryEntry, str]] = {}
    for entry in entries:
        try:
            digest = file_hash(root / entry.path)
        except OSError:
            digest = ""
        current[entry.path] = (entry, digest)

    conn = connect(db)
    try:
        # 旧索引可能没有画像表：按需补建，随后在增量段回填缺失/过期画像
        conn.execute(_PROFILE_TABLE_SQL)
        stored = dict(conn.execute("SELECT path, file_hash FROM files").fetchall())
        removed_paths = sorted(p for p in stored if p not in current)
        changed_paths = sorted(p for p, (_, digest) in current.items() if stored.get(p) != digest)
        skipped_files = len(current) - len(changed_paths)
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
                file_count=len(current),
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
        file_count=len(current),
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
