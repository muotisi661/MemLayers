"""M6 段1 SQLite 索引建库测试：两路同库、元数据、bigram 两字查询命中。"""

import json
from pathlib import Path

from backend.chunker import CHUNK_MAX_CHARS
from backend.indexer import build_index, connect, index_path, read_meta
from backend.tokenize import fts_query

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"


class FakeEmbedder:
    """确定性 512 维假 embedding，避免测试触发模型下载。"""

    model_name = "fake/test-bge-512"
    dim = 512

    def embed(self, texts):
        out = []
        for text in texts:
            seed = sum(ord(ch) for ch in text) % 97
            vec = [0.0] * self.dim
            vec[seed] = 1.0
            out.append(vec)
        return out


def test_build_index_sample_vault(tmp_path: Path):
    db = tmp_path / "index.sqlite"
    result = build_index(SAMPLE_VAULT, db_path=db, embedder=FakeEmbedder())
    assert db.is_file()
    assert result.file_count == 12
    assert result.chunk_count > 0
    assert result.embedding_model == "fake/test-bge-512"
    assert result.embedding_dim == 512
    assert result.index_bytes == db.stat().st_size > 0
    assert result.elapsed_s >= 0

    conn = connect(db)
    try:
        chunk_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        fts_count = conn.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        vec_count = conn.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
        files_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        max_len = conn.execute("SELECT MAX(LENGTH(text)) FROM chunks").fetchone()[0]
    finally:
        conn.close()
    # 两路与 chunks 一一对应，同库同事务
    assert chunk_count == fts_count == vec_count == result.chunk_count
    assert files_count == 12
    assert max_len <= CHUNK_MAX_CHARS

    # 元数据表记录模型名与维度
    meta = read_meta(db)
    assert meta["embedding_model"] == "fake/test-bge-512"
    assert meta["embedding_dim"] == "512"
    assert meta["schema_version"] == "1"

    # chunk 元数据齐全且 frontmatter 不进正文
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT path, title_chain, text, layer, verified, tags, file_hash, ordinal"
            " FROM chunks WHERE path = ? ORDER BY ordinal LIMIT 1",
            ("memory/facts/local-model-port.md",),
        ).fetchone()
        fts_text_row = conn.execute(
            "SELECT tokens FROM chunks_fts WHERE rowid ="
            " (SELECT id FROM chunks WHERE path = ? ORDER BY ordinal LIMIT 1)",
            ("memory/facts/local-model-port.md",),
        ).fetchone()
    finally:
        conn.close()
    path, title_chain, text, layer, verified, tags, digest, ordinal = row
    assert path == "memory/facts/local-model-port.md"
    assert json.loads(title_chain) == ["本地模型服务端口"]
    assert layer == "L1"
    assert verified == "2026-12-25"
    assert json.loads(tags) == ["fact", "local-model"]
    assert len(digest) == 64 and ordinal == 0
    assert "8080" in text and "tags:" not in text and "---" not in text
    # 入库侧 tokens 已按 bigram 预切分
    assert "端口" in fts_text_row[0]


def test_two_char_chinese_query_hits(tmp_path: Path):
    db = tmp_path / "index.sqlite"
    build_index(SAMPLE_VAULT, db_path=db, embedder=FakeEmbedder())
    conn = connect(db)
    try:
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?", (fts_query("端口"),)
            ).fetchall()
        ]
        paths = [
            r[0]
            for r in conn.execute(
                f"SELECT path FROM chunks WHERE id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
        ] if ids else []
        # 英文/数字串同样可命中
        num_hits = conn.execute(
            "SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (fts_query("8080"),)
        ).fetchone()[0]
    finally:
        conn.close()
    assert ids, "两字中文查询「端口」应命中至少一个 chunk"
    assert "memory/facts/local-model-port.md" in paths
    assert "kernel/KERNEL.md" in paths
    assert num_hits > 0


def test_vector_table_queryable(tmp_path: Path):
    import sqlite_vec

    db = tmp_path / "index.sqlite"
    embedder = FakeEmbedder()
    build_index(SAMPLE_VAULT, db_path=db, embedder=embedder)
    query_vec = embedder.embed(["端口"])[0]
    conn = connect(db)
    try:
        rows = conn.execute(
            "SELECT rowid FROM vec_chunks WHERE embedding MATCH ? AND k = 3",
            (sqlite_vec.serialize_float32(query_vec),),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 3


def test_default_index_path_inside_sandbox_parent(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("MEMLAYERS_INDEX_PATH", raising=False)
    sandbox = tmp_path / ".sandbox" / "vault"
    monkeypatch.setenv("MEMLAYERS_SANDBOX_DIR", str(sandbox))
    p = index_path()
    assert p == tmp_path / ".sandbox" / "index.sqlite"
