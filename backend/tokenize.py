"""CJK bigram 预切分：索引入库与查询侧共用同一套切词口径。

口径（M6 设计文档 §3）：
- 连续 CJK 片段切成重叠 bigram（两字滑窗），单字片段保留单字；
- 英文 / 数字串原样保留并转小写；
- 其余标点、空白只作分隔符，不产出 token。

依据：SQLite FTS5 自带 trigram 对两字中文查询返回空，unicode61 不分中文词，
入库前预切 bigram + 查询侧同口径切分后 OR 连接靠 BM25 排序可命中两字查询。
"""

from __future__ import annotations

import re

# CJK 统一表意文字（基本区 + 扩展 A + 兼容区）
_CJK_RANGES = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_TOKEN_RE = re.compile(rf"[{_CJK_RANGES}]+|[A-Za-z0-9]+")


def _is_cjk(run: str) -> bool:
    return bool(run) and all(
        "\u3400" <= ch <= "\u4dbf" or "\u4e00" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff"
        for ch in run
    )


def cjk_bigrams(run: str) -> list[str]:
    """把一段连续 CJK 切成重叠 bigram；长度为 1 时保留单字。"""
    if len(run) <= 1:
        return [run] if run else []
    return [run[i : i + 2] for i in range(len(run) - 1)]


def tokenize(text: str) -> list[str]:
    """按入库/查询统一口径切词，返回 token 列表（去重保序由调用方决定）。"""
    tokens: list[str] = []
    for m in _TOKEN_RE.finditer(text or ""):
        run = m.group(0)
        if _is_cjk(run):
            tokens.extend(cjk_bigrams(run))
        else:
            tokens.append(run.lower())
    return tokens


def fts_text(text: str) -> str:
    """入库用：token 以空格拼接，写入 FTS5 unicode61 表。"""
    return " ".join(tokenize(text))


def fts_query(text: str) -> str:
    """查询用：token 去重后加引号 OR 连接，避免 FTS5 运算符与短语语义干扰。"""
    seen: set[str] = set()
    parts: list[str] = []
    for tok in tokenize(text):
        if tok in seen:
            continue
        seen.add(tok)
        escaped = tok.replace('"', '""')
        parts.append(f'"{escaped}"')
    return " OR ".join(parts)
