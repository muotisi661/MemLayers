"""dream 冲突检测扩展测试：版本号 / 日期 / 价格 / IP 与主机名，以及误报控制。

口径：同主题（主题词重合 >=2）+ 同类型「单值对单值」+ 归一化后值不同 = 冲突；
值必须有明确上下文（标注 / 货币符号 / v 前缀 / IP 字面量），宁漏勿错杀。
"""

from pathlib import Path

import pytest

from backend.dream import (
    build_plan,
    detect_conflicts,
    extract_values,
    plan_fingerprint,
    ports_of,
)
from backend.parser import Layer, MemoryEntry, parse_vault

SAMPLE_VAULT = Path(__file__).resolve().parent.parent / "sample-vault"


def _entry(id_: str, content: str, verified=None, layer: Layer = Layer.L1) -> MemoryEntry:
    return MemoryEntry(id=id_, layer=layer, path=id_, title=id_, content=content, verified=verified)


def _write_vault(tmp_path: Path, files: dict[str, tuple[str | None, str]]) -> Path:
    """写一个临时 vault：files 为 相对路径 -> (verified, 正文)。"""
    vault = tmp_path / "vault"
    for rel, (verified, body) in files.items():
        path = vault / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        fm = "---\ntags: [test]\n"
        if verified:
            fm += f"verified: {verified}\n"
        fm += "---\n\n"
        path.write_text(fm + body, encoding="utf-8")
    return vault


# ---------- 1. 提取器：每种值类型 + 归一化 ----------


@pytest.mark.parametrize(
    ("text", "kind", "raw", "norm"),
    [
        ("网关客户端版本 v1.2.0。", "version", "v1.2.0", "1.2.0"),
        ("网关客户端版本号：1.2.0。", "version", "1.2.0", "1.2.0"),
        ("服务迁移截止日期：2027-01-31。", "date", "2027-01-31", "2027-01-31"),
        ("上线日期 2027年2月1日。", "date", "2027年2月1日", "2027-02-01"),
        ("订阅价格 199 元/月。", "price", "199 元/月", "CNY:199:M"),
        ("年费 $2,000/年。", "price", "$2,000/年", "USD:2000:Y"),
        ("服务地址 203.0.113.10。", "host", "203.0.113.10", "203.0.113.10"),
        ("文档站点域名 API.Example.com。", "host", "API.Example.com", "api.example.com"),
    ],
)
def test_extract_value_by_kind(text, kind, raw, norm):
    values = extract_values(text)[kind]
    assert values, f"{kind} 未提取到：{text}"
    assert values[0].raw == raw
    assert values[0].norm == norm


@pytest.mark.parametrize(
    ("a", "b", "kind"),
    [
        ("版本 v1.2.0", "版本 1.2.0", "version"),
        ("上线日期 2027-01-31", "上线日期 2027年1月31日", "date"),
        ("价格 199 元/月", "价格 ¥199/月", "price"),
        ("主机 API.Example.com", "主机 api.example.com.", "host"),
    ],
)
def test_equivalent_spellings_share_norm(a, b, kind):
    """同义写法归一化后一致，不误判为冲突。"""
    va = extract_values(a)[kind][0]
    vb = extract_values(b)[kind][0]
    assert va.norm == vb.norm
    assert va.raw != vb.raw


def test_price_requires_currency_symbol_or_unit():
    """没有货币符号/单位的裸数字不认价格（成本 3 个月、价格 200 都不提取）。"""
    assert extract_values("迁移成本 3 个月，价格待定 200")["price"] == []
    assert [v.raw for v in extract_values("迁移成本 2500 元")["price"]] == ["2500 元"]
    assert [v.raw for v in extract_values("价格 ¥199")["price"]] == ["¥199"]


def test_extractors_do_not_treat_bare_tokens_as_values():
    """裸数字/年份/小数/无单位数字不算任何可判定值（误报控制）。"""
    text = (
        "2026-12-27 样本库建立；召回率从 0.6 提到 0.85；"
        "16GB 内存跑 14B 模型；26 岁，90 天；用 Python 3.12。"
    )
    values = extract_values(text)
    assert all(not values[kind] for kind in values)
    # URL 里的 localhost 不当主机名（只由端口模式收端口）
    url_vals = extract_values("curl http://localhost:8080/health")
    assert url_vals["host"] == []
    assert [v.raw for v in url_vals["port"]] == ["8080"]


# ---------- 2. 每种值类型的自动检测 + 归并改写 ----------


@pytest.mark.parametrize(
    ("kind", "old_body", "new_body", "old_value", "new_value"),
    [
        (
            "version",
            "- 网关客户端版本 v1.2.0。\n",
            "网关客户端版本升级到 v1.3.0（旧记录，待 dream 归并修正）。\n",
            "v1.2.0",
            "v1.3.0",
        ),
        (
            "date",
            "- 服务上线日期 2027-01-15。\n",
            "服务上线日期改为 2027-02-01（旧记录，待 dream 归并修正）。\n",
            "2027-01-15",
            "2027-02-01",
        ),
        (
            "price",
            "- 云服务器预算 2500 元/年。\n",
            "云服务器预算改为 ¥3,000/年（旧记录，待 dream 归并修正）。\n",
            "2500 元/年",
            "¥3,000/年",
        ),
        (
            "host",
            "- 推理服务主机 198.51.100.12。\n",
            "推理服务主机改为 198.51.100.21（旧记录，待 dream 归并修正）。\n",
            "198.51.100.12",
            "198.51.100.21",
        ),
        (
            "host",
            "- 文档站点域名 app.example.com。\n",
            "文档站点域名改为 portal.example.com（旧记录，待 dream 归并修正）。\n",
            "app.example.com",
            "portal.example.com",
        ),
    ],
)
def test_auto_detect_and_rewrite_each_kind(
    tmp_path, kind, old_body, new_body, old_value, new_value
):
    new_expected = old_body.strip().replace(old_value, new_value)
    vault = _write_vault(
        tmp_path,
        {
            "kernel/old.md": ("2026-12-20", old_body),
            "memory/facts/new.md": ("2026-12-25", new_body),
        },
    )
    entries = parse_vault(vault)
    detected = detect_conflicts(entries)
    assert [(a.id, b.id, k) for a, b, k in detected] == [
        ("kernel/old.md", "memory/facts/new.md", kind)
    ]

    plan = build_plan(vault)
    assert plan.mode == "auto"
    assert plan.conflicts == [
        {
            "old_id": "kernel/old.md",
            "new_id": "memory/facts/new.md",
            "kind": kind,
            "old_value": old_value,
            "new_value": new_value,
        }
    ]
    rw = plan.rewrites[0]
    assert rw.kind == kind
    assert rw.old_value == old_value and rw.new_value == new_value
    assert rw.old_sentence == old_body.strip()
    assert rw.new_sentence == new_expected  # 原句改写不留补丁
    assert rw.verified_before == "2026-12-20"
    assert rw.verified_after == "2026-12-25"
    assert "verified" in rw.reason and new_value in rw.reason
    assert plan.files[0].path == "kernel/old.md"
    assert "+verified: 2026-12-25" in plan.files[0].diff
    # 源文件不被 build_plan 改写
    assert old_value in (vault / "kernel/old.md").read_text(encoding="utf-8")


def test_explicit_ids_accept_non_port_conflict(tmp_path):
    """显式传入两条 id 时也能识别版本冲突（倒序仍以 verified 较新者为新）。"""
    vault = _write_vault(
        tmp_path,
        {
            "kernel/a.md": ("2026-12-20", "网关客户端版本 v1.2.0。\n"),
            "memory/b.md": ("2026-12-25", "网关客户端版本升级到 v1.3.0。\n"),
        },
    )
    for ids in (["kernel/a.md", "memory/b.md"], ["memory/b.md", "kernel/a.md"]):
        plan = build_plan(vault, ids)
        assert plan.mode == "explicit"
        assert plan.conflicts[0]["kind"] == "version"
        assert plan.rewrites[0].target_id == "kernel/a.md"
        assert plan.rewrites[0].new_value == "v1.3.0"


def test_fingerprint_changes_when_non_port_value_changes(tmp_path):
    """非端口冲突同样纳入 fingerprint：值变了 / 文件被改了指纹就变（apply 重检口径不变）。"""
    vault = _write_vault(
        tmp_path,
        {
            "kernel/a.md": ("2026-12-20", "- 网关客户端版本 v1.2.0。\n"),
            "memory/b.md": ("2026-12-25", "网关客户端版本 v1.3.0。\n"),
        },
    )
    plan1 = build_plan(vault)
    fp1 = plan_fingerprint(plan1)
    assert plan1.conflicts and plan1.conflicts[0]["kind"] == "version"

    # 新版值被改动 → 重检方案指纹变化
    (vault / "memory/b.md").write_text(
        "---\ntags: [test]\nverified: 2026-12-25\n---\n\n网关客户端版本 v1.3.1。\n",
        encoding="utf-8",
    )
    plan2 = build_plan(vault)
    assert plan_fingerprint(plan2) != fp1
    assert plan2.rewrites[0].new_value == "v1.3.1"

    # 目标文件被改动 → 指纹同样变化
    (vault / "kernel/a.md").write_text(
        "---\ntags: [test]\nverified: 2026-12-20\n---\n\n- 网关客户端版本 v1.2.0。\n- 备注。\n",
        encoding="utf-8",
    )
    assert plan_fingerprint(build_plan(vault)) != plan_fingerprint(plan2)


# ---------- 3. 误报控制（宁漏勿错杀） ----------


def test_plain_dates_in_prose_do_not_conflict():
    """正文里没有日期语义标注的裸日期不判冲突（2026-12-27 / 2026-12-28）。"""
    a = _entry("kernel/a.md", "会议记录 2026-12-27 讨论了检索方案。")
    b = _entry("memory/b.md", "会议记录 2026-12-28 讨论了检索方案。")
    assert detect_conflicts([a, b]) == []


def test_decimal_numbers_are_not_versions():
    """召回率小数 0.6 → 0.85 不是版本号，不同也不判冲突。"""
    a = _entry("kernel/a.md", "召回率从 0.6 提到 0.85。")
    b = _entry("memory/b.md", "召回率从 0.7 提到 0.9。")
    assert detect_conflicts([a, b]) == []


def test_capacity_numbers_are_not_prices():
    """16GB 显存 / 32GB 内存没有货币语义，不判价格冲突。"""
    a = _entry("kernel/a.md", "本机 16GB 显存能跑 14B 模型。")
    b = _entry("memory/b.md", "本机 32GB 内存能跑 14B 模型。")
    assert detect_conflicts([a, b]) == []


def test_low_topic_overlap_is_not_conflict():
    """值类型相同但主题词重合不足 2，不判冲突。"""
    a = _entry("kernel/a.md", "缓存服务版本 v1.0.0。")
    b = _entry("memory/b.md", "数据库归档版本 v2.0.0。")
    assert detect_conflicts([a, b]) == []


def test_multiple_values_of_same_kind_are_skipped():
    """同类型出现多个值时不参与自动检测（宁漏勿错杀，避免把多条事实混比）。"""
    a = _entry("kernel/a.md", "网关版本 v1.0.0，插件版本 v2.0.0。")
    b = _entry("memory/b.md", "网关版本 v1.5.0。")
    assert detect_conflicts([a, b]) == []


def test_equal_values_with_different_spelling_do_not_conflict():
    """同值不同写法（¥199/月 vs 199 元/月；ISO 日期 vs 中文日期）不误报。"""
    pairs = [
        ("订阅价格 199 元/月。", "订阅价格 ¥199/月。", "price"),
        ("上线日期 2027-01-31。", "上线日期 2027年1月31日。", "date"),
        ("网关客户端版本 v1.2.0。", "网关客户端版本 1.2.0。", "version"),
    ]
    for a_text, b_text, kind in pairs:
        a = _entry("kernel/a.md", a_text)
        b = _entry("memory/b.md", b_text)
        assert detect_conflicts([a, b]) == [], kind


def test_only_l0_l1_entries_are_auto_compared():
    """L2/L3 条目不参与自动检测（即使同主题且值不同）。"""
    a = _entry("memory/facts/version.md", "网关客户端版本 v1.2.0。", layer=Layer.L1)
    b = _entry("archive/version-old.md", "网关客户端版本 v1.0.0。", layer=Layer.L3)
    c = _entry("index.md", "网关客户端版本 v0.9.0。", layer=Layer.L2)
    assert detect_conflicts([a, b, c]) == []


def test_same_pair_multiple_kinds_reports_once_with_priority():
    """一对条目同时命中端口与版本冲突时只记一次，类型按优先级取 port。"""
    a = _entry("kernel/a.md", "本地服务端口 8080，网关客户端版本 v1.2.0。")
    b = _entry("memory/b.md", "本地服务端口 9090，网关客户端版本 v1.3.0。")
    detected = detect_conflicts([a, b])
    assert len(detected) == 1
    assert detected[0][2] == "port"


def test_sample_vault_still_only_port_conflict():
    """样本库扩展后不新增误报：自动检测仍只命中端口冲突那一对。"""
    entries = parse_vault(SAMPLE_VAULT)
    detected = detect_conflicts(entries)
    assert [(a.id, b.id, k) for a, b, k in detected] == [
        ("kernel/KERNEL.md", "memory/facts/local-model-port.md", "port")
    ]
    # 预算 2500 元被提为 price，但库中没有第二条价格条目 → 不成对
    values = extract_values((SAMPLE_VAULT / "memory/facts/gpu-plan.md").read_text(encoding="utf-8"))
    assert [v.raw for v in values["price"]] == ["2500 元"]
    assert ports_of((SAMPLE_VAULT / "archive/old-port-note.md").read_text(encoding="utf-8")) == [
        "11434"
    ]
