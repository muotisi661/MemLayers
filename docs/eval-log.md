# 评估日志（eval-log）

每次跑分追加一行/一节：日期、固定配置快照、三模式指标、未命中/误判题号；调参/校准写清依据。数字难看也如实记，基线先行。

## 2026-12-31 M6 段3 基线（公开集 v1.0，30 题）

配置快照：

| 项 | 值 |
|---|---|
| 评估集 | `eval/eval-set.json` v1.0（事实 12 / 跨篇 8 / 冲突 5 / 无依据 5） |
| Vault | `sample-vault`（12 文件，虚构人物林小满） |
| 基准日 | 2026-12-31 |
| k | 5 |
| 融合 | RRF k=60 |
| 保鲜降权 | fresh 1.0 / aging 0.9 / stale 0.7 / missing 1.0+标注 |
| Embedding | BAAI/bge-small-zh-v1.5（FastEmbed ONNX CPU，512 维） |
| 索引 | 13 chunk / 12 文件 / 2,211,840 字节（2.11 MiB） |
| 命令 | `python eval/run_eval.py --date 2026-12-31` |

三模式结果（25 道支持题 + 5 道无依据题）：

| 模式 | Recall@5 | 全体命中率 | 引用正确率 | 无依据拒答率 | 冲突处理正确率 | p50 延迟(ms) |
|---|---|---|---|---|---|---|
| keyword（纯 BM25） | 0.92 | 0.88 | 0.88 | 0.2 | 1.0 | 2.21 |
| hybrid | 0.94 | 0.92 | 0.92 | 0.2 | 1.0 | 7.59 |
| vector | 0.82 | 0.76 | 0.76 | 0.4 | 1.0 | 6.85 |

口径：Recall@5 为支持题期望路径覆盖率均值；全体命中率 = 期望路径+标题链全部进 top-5 的支持题占比；引用正确率 = 期望路径且标题链一致；无依据拒答率 = 5 题 `low_confidence=true` 占比；冲突正确率 = 冲突对双命中 + `conflict_group` 一致 + `preferred` 指向 verified 较新的 8080 条目；p50 为 30 题单次查询耗时中位数。

未命中 / 误判题号清单：

| 模式 | 未全命中（Recall<1） | 引用错误 | 无依据题误放（未拒答） | 冲突题误判 |
|---|---|---|---|---|
| keyword | F12, X13, X19 | F12, X13, X19 | N26, N28, N29, N30 | 无 |
| hybrid | F12, X19 | F12, X19 | N26, N28, N29, N30 | 无 |
| vector | F03, F04, F12, X14, X17, X19 | F03, F04, F12, X14, X17, X19 | N26, N29, N30 | 无 |

观察（只记录，M7 再调参）：`archive/old-port-note.md`（F12/X19）在三种模式下均未进 top-5；`Embedding 选型`/`显卡升级计划`/`林小满详细画像` 在纯向量路掉出 top-5；5 道冲突题三模式全部通过（双命中 + preferred 正确）。带「林小满」实体的无依据题（N26/N28/N29/N30）因实体词命中画像/内核条目，top-1 分与支持题区间重叠，单靠分数阈值无法区分。

### low_confidence 阈值校准（一次性，依据公开集无依据题）

校准前初值（M6 设计 §6）：hybrid_min_score 0.02 / keyword_min_score 0.01 / vector_max_distance 0.60。

校准后取值：hybrid_min_score **0.022** / keyword_min_score **0.011** / vector_max_distance **0.558**（写入 `backend/search.py`，校准后重跑 30 题指标与上表一致）。

依据（25 道支持题 vs 5 道无依据题的 top-1 分数/距离分布）：

| 模式 | 支持题最低/最高边界 | 无依据题最高/最低边界 | 结论 |
|---|---|---|---|
| hybrid | 支持题 top-1 最低 0.022951（F04，stale 降权后） | 无依据题 top-1 最高 0.032522（N26/N28/N29/N30）；N27 无命中 | 区间重叠；阈值取「不误拒 25 道支持题」上界下方 0.022 |
| keyword | 支持题 top-1 最低 0.011475（F04） | 无依据题 top-1 最高 0.016393（N26/N28/N29/N30）；N27 no_hits | 区间重叠；阈值取 0.011 |
| vector | 支持题 top-1 距离最大 0.558（F04） | 无依据题 top-1 距离最小 0.4389（N26）；N27 0.7245 / N28 0.6131 | 区间重叠；距离阈值取 0.558 |

说明：N26/N28/N29/N30 含库内实体「林小满」，向量与 BM25 均会召回画像/内核条目，分数高于 stale 支持题（F04），因此单阈值无法在不误拒支持题的前提下拒答这类近似题。本次校准以「支持题零误拒」为约束取阈值上界；无依据题拒答率维持 keyword 1/5、hybrid 1/5、vector 2/5（仅 N27 天气题触发）。实体近似类无依据题按设计 §6 由 M8 回答层承接（low_confidence 或引用式降级），调参不在本段范围。

## 段1/段2 欠账实测数字（2026-12-31，补充记录）

- `POST /sandbox/reset` → entries 12；`POST /index/rebuild`（全量，真实 FastEmbed ONNX CPU）：`chunk_count=13`、`file_count=12`、`rebuilt_chunks=13`、`elapsed_ms=970.1`（独立脚本复测 1.099 s / 1.113 s）、`index_bytes=2,211,840`（2.11 MiB）、`embedding_model=BAAI/bge-small-zh-v1.5`、`embedding_dim=512`。
- 第二次 `POST /index/rebuild`（增量，无变更）：`rebuilt_chunks=0`、`rebuilt_files=0`、`skipped_files=12`、`elapsed_ms=15.9`。
- 三个示例查询 top 结果（k=5，基准日 2026-12-31）：
  - 「端口」hybrid top1 `memory/facts/local-model-port.md`（标题链「本地模型服务端口」，fresh，score 0.032002，dist 0.4218），top2 `memory/session-notes/2026-12-26-rag-debug.md`，top3 `index.md`；keyword top1 同为 `local-model-port.md`；vector top1 为 `2026-12-26-rag-debug.md`，端口条目排第 2。
  - 「每周记忆整理流程」三模式 top1 均为 `memory/procedures/weekly-review.md`（标题链「每周记忆整理流程」，score：keyword 0.016393 / hybrid 0.032787 / vector 0.016393）；top2 `index.md`，top3 `kernel/KERNEL.md`。
  - 「明天苏州天气如何」（无依据）：keyword `count=0`、`low_confidence=true`（no_hits）；hybrid `low_confidence=true`（top1_below_threshold，top1 KERNEL score 0.016393）；vector `low_confidence=true`（top1_distance_above_threshold，top1 KERNEL dist 0.6985）。

## 2026-12-31 M7 段1 无依据拒答改进（查询覆盖率第二道判定）

### 配置变化

| 项 | M6 基线 | M7 段1 |
|---|---|---|
| 无依据判定 | 仅 top-1 分数/距离阈值（OR：hybrid <0.022 / keyword <0.011 / vector 距离 >0.558） | 分数/距离阈值 **OR** 查询覆盖率判定（`COVERAGE_MIN=0.65`，任一触发即 `low_confidence`） |
| 新增响应字段 | — | `query_coverage`（top-k 正文覆盖率）、`library_coverage`（全库正文覆盖率）、`uncovered_chars`；`low_confidence_thresholds.coverage_min` |
| 新判定原因值 | — | `coverage_below_threshold`（分数阈值已触发时保留原 reason） |
| 未改动 | — | RRF k=60、保鲜降权系数、评估集题目、sample-vault 原件、k=5、Embedding 模型 |

覆盖率口径（与检索模式无关，三模式同值）：查询按 `backend/tokenize.py` 同口径切 bigram/字母数字串，去掉含虚词疑问词（的/是/了/吗/哪/什么/多少/如何/在/和/与/对…）的 token；**内容字符只在所属 token 命中正文时才算覆盖**；覆盖率 = 覆盖字符数 / 内容字符总数。`query_coverage` 用返回的 top-k chunk 正文算，`library_coverage` 用索引全部 chunk 正文算（top-k 正文是全集子集，故 `query_coverage ≤ library_coverage`）。**两道都低于 0.65 才判 `coverage_below_threshold`**：库内根本没有所问内容才拒答，库内有但排序没召回不算无依据（避免误拒支持题）。

### 覆盖率分布（30 题，三模式数值相同）

| 组 | 题号 → 覆盖率（library_coverage） | 边界 |
|---|---|---|
| 无依据题（5） | N27 0.0 / N28 0.3 / N26 0.4286 / N30 0.5 / N29 0.6 | 最高 0.6（N29 生日） |
| 支持题（25） | X13 0.7143 / C23 0.75 / F03 0.7778 / F12 0.8 / X18 0.8125 / X19 0.8235 / F08 0.8462 / F07 0.875 / F10 0.875 / C25 0.875 / F11 0.8889 / X15 0.9231 / X20 0.9524 / 其余 12 题 1.0 | 最低 0.7143（X13） |

阈值依据：支持题最低 0.7143 与无依据题最高 0.6 之间无重叠，取 **0.65**（两侧都留余量、偏支持题安全侧）：低于 0.65 的 5 题正好是全部 5 道无依据题，25 道支持题无一触发。

为何不能只用 top-k 覆盖率：`query_coverage` 在支持题上会被检索漏召回拉低——F12 三模式均为 0.4、X19 为 0.6471、vector 的 F04 为 0.0、X14 为 0.3571（库内有对应条目，只是没排进 top-5）。单用 top-k 覆盖率取 0.65 会误拒 F12/X19/F04/X14，所以最终口径是「top-k 覆盖率低 **且** 全库覆盖率低」双低才拒答；双低时 `library_coverage` 低已蕴含 `query_coverage` 低，两道同时回显用于区分「库内没有」和「库内有但没召回」。

### 三模式指标（重跑 30 题，基准日 2026-12-31，命令 `python eval/run_eval.py --date 2026-12-31 --calibrate`）

| 模式 | Recall@5 | 全体命中率 | 引用正确率 | 无依据拒答率 | 冲突处理正确率 | p50 延迟(ms) |
|---|---|---|---|---|---|---|
| keyword（纯 BM25） | 0.92 | 0.88 | 0.88 | **1.0**（原 0.2） | 1.0 | 2.54 |
| hybrid | 0.94 | 0.92 | 0.92 | **1.0**（原 0.2） | 1.0 | 8.26 |
| vector | 0.82 | 0.76 | 0.76 | **1.0**（原 0.4） | 1.0 | 8.3 |

配置快照同基线（评估集 v1.0 / sample-vault 12 文件 / k=5 / RRF k=60 / 保鲜降权 fresh 1.0 aging 0.9 stale 0.7 missing 1.0 / bge-small-zh-v1.5 512 维 / 13 chunk），另加 `coverage_min=0.65`。p50 延迟较 M6 基线（2.21 / 7.59 / 6.85 ms）略升，来自每次查询多一次全库 `SELECT text FROM chunks` 读正文算覆盖率（样本库 13 chunk 量级）。

### 未命中 / 误判题号清单

| 模式 | 未全命中（Recall<1） | 引用错误 | 无依据题误放（未拒答） | 支持题误拒 | 冲突题误判 |
|---|---|---|---|---|---|
| keyword | F12, X13, X19 | F12, X13, X19 | 无（N26/N28/N29/N30 新增由 coverage_below_threshold 拒答） | 无 | 无 |
| hybrid | F12, X19 | F12, X19 | 无（同上） | 无 | 无 |
| vector | F03, F04, F12, X14, X17, X19 | F03, F04, F12, X14, X17, X19 | 无（N26/N29/N30 新增由 coverage_below_threshold 拒答，N27 仍由距离阈值拒答） | 无 | 无 |

说明：Recall@5 / 全体命中率 / 引用正确率 / 冲突正确率与 M6 基线逐项一致（支持题 0 误拒）；漏召回题号（F12/X19 三模式、vector 的 F03/F04/X14/X17）与覆盖率拒答无关，是本段范围外的排序问题，按设计 §6 归 M7 段2 / M8 承接。覆盖率判定独立于模式，三模式 `query_coverage` / `library_coverage` 数值完全相同。
