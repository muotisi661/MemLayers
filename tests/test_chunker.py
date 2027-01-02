"""M6 段1 切分器测试：无标题、标题层级、超长段二次切、frontmatter 不进正文。"""

from datetime import date
from pathlib import Path

from backend.chunker import CHUNK_MAX_CHARS, CHUNK_OVERLAP, chunk_entry, file_hash
from backend.parser import parse_entry

TODAY = date(2026, 12, 27)


def _entry(tmp_path: Path, name: str, text: str):
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return parse_entry(p, tmp_path, today=TODAY), p


def test_untitled_document_is_single_chunk(tmp_path: Path):
    body = "第一段内容，讲的是本地端口。\n\n第二段补充说明，没有标题。"
    entry, p = _entry(tmp_path, "plain.md", f"---\ntags: [fact]\nverified: 2026-12-20\n---\n\n{body}\n")
    chunks = chunk_entry(entry, file_hash(p))
    assert len(chunks) == 1
    c = chunks[0]
    assert c.path == "plain.md"
    assert c.title_chain == ["plain"]  # 无标题回退到文件名派生的标题
    assert c.text == body
    assert c.ordinal == 0
    assert c.layer == "L2"
    assert c.tags == ["fact"]
    assert c.verified == "2026-12-20"
    assert len(c.file_hash) == 64


def test_frontmatter_never_enters_chunk_body(tmp_path: Path):
    fm = "---\ntags: [fact, local-model]\nverified: 2026-12-25\ntitle: 端口笔记\n---\n"
    body = "# 端口\n\n服务走 8080 端口。"
    entry, p = _entry(tmp_path, "note.md", fm + "\n" + body + "\n")
    chunks = chunk_entry(entry, file_hash(p))
    assert chunks
    joined = "\n".join(c.text for c in chunks)
    assert "tags:" not in joined and "verified:" not in joined
    assert "---" not in joined
    assert "2026-12-25" not in joined
    # 元数据仍然随 chunk 保留
    assert chunks[0].tags == ["fact", "local-model"]
    assert chunks[0].verified == "2026-12-25"
    assert chunks[0].title_chain == ["端口"]


def test_heading_hierarchy_title_chain(tmp_path: Path):
    text = (
        "# 根标题\n\n"
        "根正文。\n\n"
        "## 子节一\n\n"
        "子节一正文。\n\n"
        "### 孙节\n\n"
        "孙节正文。\n\n"
        "## 子节二\n\n"
        "子节二正文。\n\n"
        "# 另一个根\n\n"
        "另一个根正文。\n"
    )
    entry, p = _entry(tmp_path, "tree.md", text)
    chunks = chunk_entry(entry, file_hash(p))
    chains = [c.title_chain for c in chunks]
    assert chains == [
        ["根标题"],
        ["根标题", "子节一"],
        ["根标题", "子节一", "孙节"],
        ["根标题", "子节二"],
        ["另一个根"],
    ]
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


def test_heading_inside_code_fence_not_split(tmp_path: Path):
    text = "# 代码\n\n```python\n# 这不是标题\nprint(1)\n```\n\n结尾。\n"
    entry, p = _entry(tmp_path, "code.md", text)
    chunks = chunk_entry(entry, file_hash(p))
    assert len(chunks) == 1
    assert chunks[0].title_chain == ["代码"]
    assert "# 这不是标题" in chunks[0].text


def test_long_section_split_by_paragraph_with_overlap(tmp_path: Path):
    # 每段约 300 字符，5 段远超 800；有空行段落边界
    para = "这是一段测试文本，" + "记忆治理分层检索" * 35 + "。"
    body = "# 长文\n\n" + "\n\n".join(f"第{i}段：{para}" for i in range(6))
    entry, p = _entry(tmp_path, "long.md", body)
    chunks = chunk_entry(entry, file_hash(p))
    assert len(chunks) > 1
    assert all(len(c.text) <= CHUNK_MAX_CHARS for c in chunks)
    assert all(c.title_chain == ["长文"] for c in chunks)
    # 相邻 chunk 保留 80 字符重叠
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt.text[:CHUNK_OVERLAP] == prev.text[-CHUNK_OVERLAP:]
    # 重新拼接后可还原全部段落关键字
    merged = "".join(c.text for c in chunks)
    assert all(f"第{i}段" in merged for i in range(6))


def test_single_giant_paragraph_hard_split(tmp_path: Path):
    body = "# 巨段落\n\n" + "无空行超长文本" * 250
    entry, p = _entry(tmp_path, "giant.md", body)
    chunks = chunk_entry(entry, file_hash(p))
    assert len(chunks) >= 3
    assert all(len(c.text) <= CHUNK_MAX_CHARS for c in chunks)
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt.text[:CHUNK_OVERLAP] == prev.text[-CHUNK_OVERLAP:]


def test_empty_body_yields_no_chunk(tmp_path: Path):
    entry, p = _entry(tmp_path, "empty.md", "---\ntags: [x]\n---\n\n")
    assert chunk_entry(entry, file_hash(p)) == []


def test_heading_only_section_not_emitted_as_chunk(tmp_path: Path):
    """只有标题行、没有正文的空节不成 chunk；父标题仍保留在子节 title_chain。"""
    text = (
        "# 文档\n\n"
        "## 空节\n\n"
        "### 有内容的节\n\n"
        "这里有正文。\n\n"
        "## 另一个空节\n"
    )
    entry, p = _entry(tmp_path, "empty-headings.md", text)
    chunks = chunk_entry(entry, file_hash(p))
    assert [c.title_chain for c in chunks] == [["文档", "空节", "有内容的节"]]
    assert "这里有正文" in chunks[0].text


def test_heading_only_document_yields_no_chunk(tmp_path: Path):
    entry, p = _entry(tmp_path, "headings-only.md", "# 标题\n\n## 子标题\n")
    assert chunk_entry(entry, file_hash(p)) == []
