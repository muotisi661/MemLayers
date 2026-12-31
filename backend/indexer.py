"""M6 段1 索引建库：单文件 SQLite，向量路 sqlite-vec + 关键词路 FTS5。

口径（M6 设计文档 §3）：
- 向量路 vec0 虚拟表（维度随 embedder，默认 512），关键词路 FTS5 unicode61 +
  CJK bigram 预切分；
- 两路同库同事务写入；
- 索引文件默认落沙盒目录同级（.sandbox/index.sqlite，已被 .gitignore 覆盖），
  可用 MEMLAYERS_INDEX_PATH 覆盖；
- 元数据表记录 embedding 模型名与维度。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from .chunker import CHUNK_MAX_CHARS, CHUNK_OVERLAP, Chunk, chunk_entry, file_hash
from .embedding import Embedder, FastEmbedder
from .parser import parse_vault
from .sandbox import sandbox_dir
from .tokenize import fts_text

SCHEMA_VERSION = "1"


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
        CREATE INDEX idx_chunks_path ON chunks(path);
        CREATE VIRTUAL TABLE chunks_fts USING fts5(tokens, tokenize='unicode61');
        CREATE VIRTUAL TABLE vec_chunks USING vec0(
            embedding float[{dim}] distance_metric=cosine
        );
        """
    )


@dataclass
class BuildResult:
    """一次建库的真实产出统计。"""

    db_path: Path
    chunk_count: int
    file_count: int
    elapsed_s: float
    index_bytes: int
    embedding_model: str
    embedding_dim: int


def build_index(
    vault_root: Path,
    db_path: Path | None = None,
    embedder: Embedder | None = None,
    today: date | None = None,
) -> BuildResult:
    """全量切分给 vault 建索引：单文件 SQLite，chunks/FTS/vec 同一事务写入。"""
    import sqlite_vec

    root = Path(vault_root)
    db = Path(db_path) if db_path is not None else index_path()
    embedder = embedder or FastEmbedder()
    today = today or date.today()

    t0 = time.perf_counter()
    entries = parse_vault(root, today=today)

    chunks: list[Chunk] = []
    per_file: dict[str, tuple[str, int]] = {}
    for entry in entries:
        src = root / entry.path
        try:
            digest = file_hash(src)
        except OSError:
            digest = ""
        entry_chunks = chunk_entry(entry, digest)
        chunks.extend(entry_chunks)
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
        meta = {
            "schema_version": SCHEMA_VERSION,
            "embedding_model": embedder.model_name,
            "embedding_dim": str(embedder.dim),
            "built_at": now,
            "chunk_max_chars": str(CHUNK_MAX_CHARS),
            "chunk_overlap": str(CHUNK_OVERLAP),
            "keyword_tokenizer": "unicode61+cjk-bigram",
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


def read_meta(db_path: Path) -> dict[str, str]:
    """读索引元数据表（模型名、维度、schema 版本等）。"""
    conn = connect(db_path)
    try:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return dict(rows)
    finally:
        conn.close()
