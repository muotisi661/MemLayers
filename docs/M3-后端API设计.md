# MemLayers M3 后端 API 设计

状态：M1、M2 已验收（样本库 12 篇 + parser.py + 16 测试，CI 绿）。本方案定契约与规则，分段实现、逐段验收。

## 接口契约（第一期只做这些）

| 接口 | 用途 | 返回要点 |
|---|---|---|
| `GET /layers` | 四层概览 | 每层条目数、字符占用；L0 返回 `subitems`（KERNEL.md 上限 2200 / user.md 上限 1375，各含 chars/limit/usage_rate）与合计 limit=3575、usage_rate |
| `GET /memories?layer=L1` | 条目列表 | id、title、tags、verified、freshness（现算） |
| `GET /memories/{id}` | 条目详情 | 列表字段 + content、path、warnings；不存在 404 |
| `GET /freshness?at=2027-01-15` | 时间轴现算 | 每条在该日期的档位：新鲜/临期/过期 |
| `POST /feed` | 投喂判定（沙盒） | 判定层级 + 理由 + 若进 L0 需挤掉谁 |
| `POST /dream/preview` | 归并预览 | 改写 diff，不落盘 |
| `POST /dream/apply` | 应用归并（沙盒副本） | 新 HEAD 式回执；`POST /sandbox/reset` 一键重置 |

约束：默认只读 sample-vault；写接口只写沙盒副本，永不碰真实库；端口/路径走环境变量；一条命令本地启动；OpenAPI 文档自动生成。

## 投喂判定规则 v1（规则引擎先行，预留 LLM 切换）

按顺序命中即停，理由随结果返回（前端要展示「为什么」）：

1. **易腐值**（端口、IP、版本号、价格、日期型状态）→ L1 facts，volatility=state，保鲜 30 天。只记查法不记值的条目在理由里提示。
2. **约束/偏好类**（含「不要/必须/优先/以后都」等祈使）→ L0 候选；L0 满时返回挤掉建议（占用最大且最久未验证者），不自动挤。
3. **流程/步骤类**（含多步动词链、「先…再…」）→ L1 procedures，volatility=stable。
4. **长文/资料类**（>800 字或含链接与出处）→ L2 references。
5. **其余一句话事实** → L1 facts，volatility=external，保鲜 90 天。
6. 判定不了 → 进 inbox 待归并，理由写明缺什么信息，不硬塞层。

每条规则配 fixture：用 sample-vault 12 篇 + 新增投喂样本各测一例，断言层级与理由关键词。

## 分段下达计划（批准后执行）

- **段 1**：FastAPI 骨架 + `GET /layers` + `GET /memories`，curl 实测贴输出。
- **段 2**：`GET /memories/{id}` + `GET /freshness?at=`，含未来日期 warning 的补测（M2 遗留决议）。已落地：L0 /layers 按 amk 原口径拆两个子项配额（KERNEL 2200 / user 1375）+ 合计；verified 晚于解析日保留日期并记 warning。
- **段 3**：沙盒副本机制 + `/sandbox/reset` + `POST /feed` 规则引擎与 fixture。已落地（见下「段3 实现口径」）。
- **段 4**：`POST /dream/preview` + `/dream/apply`（端口冲突对样本做验收），README 补启动与接口说明，CI 绿收口。

每段验收口径：pytest 全过 + curl 输出 + commit hash；公开文档先扫真名/路径/账号再推。

## 段3 实现口径（已落地）

### 沙盒副本

- 源 vault：`MEMLAYERS_VAULT`，默认仓库内 `sample-vault/`（只读原件，任何写接口都不碰）。
- 沙盒目录：`MEMLAYERS_SANDBOX_DIR`，默认仓库内 `.sandbox/vault/`（已 `.gitignore`）。
- 启动（FastAPI lifespan）时把源逐文件复制到沙盒，首次请求时再兜底检查；沙盒缺失、为空或源路径变化（靠 `.memlayers-source` 标记）会自动重新复制。
- **读写口径：所有只读接口（`/layers`、`/memories`、`/memories/{id}`、`/freshness`）统一读沙盒副本**；写接口（`POST /feed` 的 `apply=true`、后续 dream/apply）只写沙盒。`POST /sandbox/reset` 清空沙盒后从源重新复制，**reset 后沙盒即样本原件**（逐字节一致）。
- 源与沙盒相同或互相嵌套时请求返回 400，防止 reset 误删源。
- `GET /sandbox` 返回 `{active, sandbox, source, entries, read_mode: "sandbox"}`。

### POST /feed 契约

请求体：`{"content": "必填", "title": "可选", "apply": false}`。

返回字段：`layer`（L0/L1/L2/inbox）、`kind`（kernel/facts/procedures/references/inbox）、`rule`（perishable/constraint/procedure/longform/one_line_fact/unclassifiable）、`reason`（中文理由：命中关键词 + 保鲜/查法提示）、`volatility`、`shelf_life_days`、`target_path`（相对沙盒的路径建议）、`tags`、`warnings`、`apply_requested`、`applied`、`written_path`（相对沙盒，未写入为 null）、`l0`（仅 L0 候选：`subitem/limit/current_chars/chars_after/full`，满时附 `eviction`）。

判定顺序（`backend/rules.py`，命中即停）：

| 规则 | 判据 | 落点 | volatility / 保鲜 |
|---|---|---|---|
| 0 判不了 | 空、无有效文字、疑问句（`?`/`？` 或「吗」结尾）、过短（<8 非空白字符） | `inbox/` 待归并 | 无 |
| 1 易腐值 | 端口、IP、版本号、价格、日期型状态（截止/到期/有效期…） | L1 `memory/facts/` | state / 30 天；理由提示是否已记查法 |
| 2 约束/偏好 | 不要、必须、优先、以后都、一律、务必… 等祈使 | L0 候选 `kernel/KERNEL.md` | 无 |
| 3 流程/步骤 | 先…再、然后、步骤、流程、编号步骤 ≥2 条 | L1 `memory/procedures/` | stable / 无 |
| 4 长文/资料 | 非空白字符 >800，或含链接与出处 | L2 `references/` | stable / 无 |
| 5 一句话事实 | 其余陈述句（≥8 非空白字符） | L1 `memory/facts/` | external / 90 天 |
| 6 判不了 | 同规则 0 | `inbox/` | 无 |

路径口径：`memory/` 下的一切由 parser 归 L1（M2 口径不动）；L2 资料落 vault 根 `references/`（与 `index.md` 同在根部，parser 归 L2）；判不了的落 vault 根 `inbox/` 等待人工归并（`layer` 字段返回 `inbox`）。

L0 候选与挤掉建议：

- 满的判定：KERNEL.md 正文 chars + 追加行（`- ` 前缀 + 内容 + 换行）> 2200。
- 满时不写入（即使 `apply=true`），返回 `l0.full=true`、`l0.eviction`，`auto_evict=false`，`warnings` 说明未写入。
- 挤掉建议排序：**占用最大优先（chars 降序），并列时最久未验证优先（age_days 降序）**；`suggested` 为首项，`candidates` 列出全部 L0 子项。
- 未满且 `apply=true`：作为一条 `- 约束` 列表项追加到 `kernel/KERNEL.md`（原 verified 不改）。
- 其他层 `apply=true`：按 `target_path` 写入沙盒（frontmatter 带 tags/verified/volatility/shelf_life_days）；同名已存在自动加 `-2`、`-3` 不覆盖；slug 由标题或内容清洗生成（链接不参与文件名），路径越出沙盒一律 400。

### 段3 测试

- `tests/test_feed.py`：6 条规则各一例（层级 + 理由关键词 + 默认不落盘）、长文按字数 >800、过短/空进 inbox、sample-vault 12 篇全部可判定不进 inbox、`apply` 落盘详情、重名不覆盖、inbox 落点、L0 未满追加、L0 满只给挤掉建议不写、并列按最久未验证排序、请求体校验 422。
- `tests/test_sandbox.py`：启动复制与源逐字节一致、只读接口读沙盒（改沙盒即反映、源不变）、写只落沙盒且源 hash 未变、reset 恢复（新增/改写都还原）、沙盒目录环境变量与换源自动重拷、沙盒=源或嵌套 400、标题穿越不可能。
