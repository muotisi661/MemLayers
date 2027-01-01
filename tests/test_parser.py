"""M2 数据层解析器测试：四档 freshness、冲突对、无 frontmatter、日期异常、today 注入、全量 11 条。"""

from datetime import date
from pathlib import Path

from backend.parser import Freshness, Layer, freshness_of, parse_entry, parse_vault

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"
TODAY = date(2026, 12, 27)


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# ---------- 全量解析 sample-vault ----------


def test_parse_vault_full_sample_count_matches_files():
    # 实际仓库里 sample-vault 是 14 个 md（设计文档/交接说 11，差在 memory/facts 有 5 个）；
    # 口径是「条目数与文件数一致」，这里按实际文件数断言
    md_files = sorted(SAMPLE_VAULT.rglob("*.md"))
    entries = parse_vault(SAMPLE_VAULT, today=TODAY)
    assert len(md_files) == 14
    assert len(entries) == len(md_files)
    # 全量 0 异常
    assert all(e.warnings == [] for e in entries)
    # id 稳定、按 id 排序、path == id
    ids = [e.id for e in entries]
    assert ids == sorted(ids)
    assert all(e.path == e.id for e in entries)


def test_layers_and_basic_fields():
    entries = {e.id: e for e in parse_vault(SAMPLE_VAULT, today=TODAY)}
    assert entries["kernel/KERNEL.md"].layer == Layer.L0
    assert entries["memory/facts/local-model-port.md"].layer == Layer.L1
    assert entries["index.md"].layer == Layer.L2
    assert entries["archive/old-port-note.md"].layer == Layer.L3
    # tags / title / verified
    port = entries["memory/facts/local-model-port.md"]
    assert port.title == "本地模型服务端口"  # 无 frontmatter title，取首个 H1
    assert port.tags == ["fact", "local-model"]
    assert port.verified == date(2026, 12, 25)
    assert "8080" in port.content and "11434" in port.content


# ---------- 四档 freshness（基于 sample-vault，today=2026-12-27） ----------


def test_freshness_four_buckets():
    entries = {e.id: e for e in parse_vault(SAMPLE_VAULT, today=TODAY)}
    # fresh: 12-25（距 2 天）
    assert entries["memory/facts/local-model-port.md"].freshness == Freshness.FRESH
    # aging: 11-02（距 55 天）
    assert entries["memory/user-profiles/lin-xiaoman.md"].freshness == Freshness.AGING
    # stale: 08-14（距 135 天）
    assert entries["memory/facts/gpu-plan.md"].freshness == Freshness.STALE
    # missing: 无 verified
    assert entries["memory/facts/embedding-choice.md"].freshness == Freshness.MISSING
    assert entries["memory/facts/embedding-choice.md"].verified is None


def test_freshness_thresholds_exact():
    assert freshness_of(date(2026, 11, 27), date(2026, 12, 27)) == Freshness.FRESH  # 30 天
    assert freshness_of(date(2026, 11, 26), date(2026, 12, 27)) == Freshness.AGING  # 31 天
    assert freshness_of(date(2026, 9, 28), date(2026, 12, 27)) == Freshness.AGING  # 90 天
    assert freshness_of(date(2026, 9, 27), date(2026, 12, 27)) == Freshness.STALE  # 91 天
    assert freshness_of(None, date(2026, 12, 27)) == Freshness.MISSING


# ---------- today 注入 ----------


def test_today_injection_changes_freshness():
    path = SAMPLE_VAULT / "memory/facts/local-model-port.md"
    fresh = parse_entry(path, SAMPLE_VAULT, today=date(2026, 12, 27))
    stale = parse_entry(path, SAMPLE_VAULT, today=date(2027, 5, 1))
    assert fresh.freshness == Freshness.FRESH
    assert stale.freshness == Freshness.STALE
    assert fresh.verified == stale.verified  # verified 本身不随 today 变


# ---------- 冲突对可识别 ----------


def test_conflict_pair_identifiable():
    entries = {e.id: e for e in parse_vault(SAMPLE_VAULT, today=TODAY)}
    # 旧端口 11434：L0 kernel 里的旧约束 + L3 archive 历史
    assert "11434" in entries["kernel/KERNEL.md"].content
    assert "11434" in entries["archive/old-port-note.md"].content
    # 新端口 8080：L1 新事实
    new_fact = entries["memory/facts/local-model-port.md"]
    assert "8080" in new_fact.content
    # 以端口串为线索能定位到冲突双方
    port_11434 = [e.id for e in entries.values() if "11434" in e.content]
    port_8080 = [e.id for e in entries.values() if "8080" in e.content]
    assert "kernel/KERNEL.md" in port_11434 and "archive/old-port-note.md" in port_11434
    # archive 条目同时提到新旧端口（说明迁移），新事实是 L1 的 local-model-port
    assert "memory/facts/local-model-port.md" in port_8080
    assert new_fact.layer == Layer.L1
    # 冲突对：同一件事（本地模型服务端口）在 L0/L1/L3 三处出现，结论不同
    assert "11434" in entries["kernel/KERNEL.md"].content  # 旧约束（待 dream 修正）
    assert "8080" in new_fact.content  # 新事实


# ---------- 边界：无 frontmatter / 未闭合 / 日期异常 / tags 异常 ----------


def test_no_frontmatter(tmp_path):
    f = _write(tmp_path, "memory/facts/no-fm.md", "# 只有标题\n\n正文一行。\n")
    e = parse_entry(f, tmp_path, today=TODAY)
    assert e.warnings == []  # 无 frontmatter 是合法情况，记 missing 不算异常
    assert e.verified is None
    assert e.freshness == Freshness.MISSING
    assert e.tags == []
    assert e.title == "只有标题"  # 无 title 时取首个 H1
    assert "正文一行" in e.content


def test_title_falls_back_to_stem(tmp_path):
    f = _write(tmp_path, "memory/facts/plain-note.md", "没有标题也没有 frontmatter。\n")
    e = parse_entry(f, tmp_path, today=TODAY)
    assert e.title == "plain-note"
    assert e.layer == Layer.L1


def test_frontmatter_title_wins(tmp_path):
    text = "---\ntitle: 手写标题\ntags: [fact]\nverified: 2026-12-27\n---\n\n# H1 标题\n"
    e = parse_entry(_write(tmp_path, "memory/facts/t.md", text), tmp_path, today=TODAY)
    assert e.title == "手写标题"
    assert e.warnings == []


def test_unclosed_frontmatter_is_warning(tmp_path):
    text = "---\ntags: [fact]\nverified: 2026-12-27\n\n# 未闭合\n\n正文。\n"
    e = parse_entry(_write(tmp_path, "memory/facts/unclosed.md", text), tmp_path, today=TODAY)
    assert any("未闭合" in w for w in e.warnings)
    assert e.verified is None
    assert e.freshness == Freshness.MISSING
    assert e.title == "未闭合"


def test_bad_verified_date_is_warning(tmp_path):
    bad_cases = ["2026-13-45", "2026/12/27", "昨天", ""]
    for i, raw in enumerate(bad_cases):
        text = f"---\ntags: [fact]\nverified: {raw}\n---\n\n# 日期坏样例\n"
        f = _write(tmp_path, f"memory/facts/bad-{i}.md", text)
        e = parse_entry(f, tmp_path, today=TODAY)
        assert e.verified is None, raw
        assert e.freshness == Freshness.MISSING, raw
        assert any("verified" in w for w in e.warnings), raw
        assert e.title == "日期坏样例"


def test_future_verified_is_warning(tmp_path):
    # M2 遗留决议：verified 晚于解析日不算非法，保留日期并记 warning
    text = "---\ntags: [fact]\nverified: 2027-01-01\n---\n\n# 未来日期\n\n正文。\n"
    e = parse_entry(_write(tmp_path, "memory/facts/future.md", text), tmp_path, today=TODAY)
    assert e.verified == date(2027, 1, 1)
    assert e.freshness == Freshness.FRESH  # 负 age 按现行阈值归 fresh
    assert any("未来日期" in w for w in e.warnings)
    # 当天日期不记 warning
    text_same = "---\ntags: [fact]\nverified: 2026-12-27\n---\n\n# 当天\n"
    e2 = parse_entry(_write(tmp_path, "memory/facts/same.md", text_same), tmp_path, today=TODAY)
    assert e2.warnings == []


def test_duplicate_frontmatter_keys_is_warning(tmp_path):
    text = "---\ntags: [fact]\nverified: 2026-12-27\nverified: 2026-12-01\n---\n\n# 重复键\n"
    e = parse_entry(_write(tmp_path, "memory/facts/dup.md", text), tmp_path, today=TODAY)
    assert any("重复键" in w for w in e.warnings)
    assert e.verified == date(2026, 12, 27)  # 取首个匹配，与 amk freshness_report 口径一致


def test_tags_with_key_value_pair_is_warning(tmp_path):
    text = "---\ntags:\n  - fact\n  - source: http://example.com\n---\n\n# 混键值\n"
    e = parse_entry(_write(tmp_path, "memory/facts/mixed.md", text), tmp_path, today=TODAY)
    assert any("混进了键值对" in w for w in e.warnings)


# ---------- parse_vault 跳过规则与降级 ----------


def test_parse_vault_skips_obsidian_and_readme(tmp_path):
    _write(tmp_path, "README.md", "# 说明\n")
    _write(tmp_path, ".obsidian/notes.md", "---\ntags: [x]\n---\n\n隐藏\n")
    _write(tmp_path, "memory/facts/keep.md", "---\ntags: [fact]\n---\n\n# 保留\n")
    entries = parse_vault(tmp_path, today=TODAY)
    assert [e.id for e in entries] == ["memory/facts/keep.md"]


def test_parse_vault_does_not_stop_on_bad_file(tmp_path):
    _write(tmp_path, "memory/facts/a-bad.md", "---\nverified: 9999-99-99\n---\n\n# 坏日期\n")
    _write(tmp_path, "memory/facts/b-good.md", "---\nverified: 2026-12-27\n---\n\n# 好\n")
    entries = parse_vault(tmp_path, today=TODAY)
    assert len(entries) == 2
    assert entries[0].freshness == Freshness.MISSING
    assert entries[0].warnings
    assert entries[1].freshness == Freshness.FRESH
    assert entries[1].warnings == []
