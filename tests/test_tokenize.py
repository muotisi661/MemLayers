"""M6 段1 CJK bigram 切分函数测试。"""

from backend.tokenize import cjk_bigrams, fts_query, fts_text, tokenize


def test_cjk_overlapping_bigrams():
    assert cjk_bigrams("端口") == ["端口"]
    assert cjk_bigrams("本地模型") == ["本地", "地模", "模型"]
    # 单字保留单字
    assert cjk_bigrams("猫") == ["猫"]
    assert cjk_bigrams("") == []


def test_english_and_numbers_lowercased_whole():
    assert tokenize("FastAPI 8080 llama.cpp") == ["fastapi", "8080", "llama", "cpp"]
    assert tokenize("本地端口 8080") == ["本地", "地端", "端口", "8080"]


def test_fts_text_and_query_share_tokenization():
    assert fts_text("本地端口") == "本地 地端 端口"
    # 两字中文查询切成单个 bigram
    assert fts_query("端口") == '"端口"'
    # 查询侧同口径切分后 OR 连接，去重保序
    q = fts_query("本地端口 端口")
    assert q == '"本地" OR "地端" OR "端口"'
    # 引号转义，避免破坏 FTS5 查询语法
    assert fts_query('a"b') == '"a" OR "b"'
