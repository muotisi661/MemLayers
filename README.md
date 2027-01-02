# MemLayers

**中文** | [English](README.en.md)

**带分层记忆治理的个人 AI Agent 系统 —— 本地模型驱动、离线可跑、开源。**

A personal AI agent system with layered memory governance — local-model driven, open source.

**v0.5.0** · 334 项测试全绿 · MIT

[项目主页](https://muotisi661.github.io/MemLayers/) · [Releases](https://github.com/muotisi661/MemLayers/releases) · [更新日志](CHANGELOG.md) · [评估日志](docs/eval-log.md)

大多数 AI 助手的「记忆」只是一段不断变长的聊天记录。MemLayers 把记忆当成需要治理的资产：
分层存放、带保鲜期、过期要重新验证、冲突时改写原句而不是叠补丁。

## 功能总览

| 能力 | 说明 |
|---|---|
| **四层记忆可视化** | L0 KERNEL / L1 VAULT / L2 INDEX / L3 ARCHIVE 四层玻璃板、L0 双配额条、保鲜衰减时间轴、dream 归并 diff、投喂判定；单页前端无构建、无外部 CDN，离线可开 |
| **保鲜感知检索与问答** | BM25 + 向量混合检索（RRF k=30）、保鲜降权、单值冲突（端口/版本/日期/价格/主机）与语义冲突标注、覆盖率拒答；`/ask` 带引用回答，未配置 LLM 时摘录式降级 |
| **MCP 只读 + 写开关** | 官方 Python SDK、stdio 接入 Claude Code / Cursor：默认五件只读工具 + 三类只读资源；`MEMLAYERS_MCP_WRITE=1` 才注册六件写工具（合计十一件），只写沙盒副本 |
| **摄入先审后入** | 文本 / 网页 / 音视频（yt-dlp + faster-whisper 本地转录）先落 `pending` 待审卡片，人工确认才落沙盒；失败任务留档并带错误码与降级提示 |

## 界面截图

> 均为本地 `http://127.0.0.1:8000` 真实页面截取：桌面视口宽 1280，移动端 390；截图前沙盒已重置为初始 12 条样本。演示数据为虚构样本，不含真实个人信息。

### 四层总览

![四层总览：hero 记忆总量、四层玻璃板与 L0 双配额条](docs/assets/overview.png)

hero 记忆总量（条数/字符）与 L0–L3 四层玻璃板，L0 卡片带 KERNEL 2200 / user 1375 双配额条。

### 保鲜时间轴

![保鲜时间轴：滑杆调基准日，四档计数随动](docs/assets/timeline.png)

拖动日期滑杆（基准日 +21 天）后，新鲜/临期/过期/缺 verified 四档计数按 `GET /freshness?at=` 现算。

### 投喂判定

![投喂判定：易腐示例判定为 L1 并写入沙盒](docs/assets/feed.png)

填入易腐示例「本地端口是 8080」→「判定」给出层级 L1 与理由 →「写入沙盒」落副本并留回执。

### 摄入待审区

![摄入待审区：两张待审卡片的候选要点、mode 徽标、相似/冲突预检与确认入库按钮](docs/assets/review.png)

两条合成文本摄入任务停在 `pending` 待审区：卡片展示候选要点、`mode: extractive 摘录式` 与降级原因、建议层级、预检相似路径与冲突说明（仅标注不拦截）、阶段耗时与任务 ID；点「确认入库」才经 `/feed` 规则落沙盒，「丢弃」只改状态。

### dream 归并

![dream 归并：端口 11434 → 8080 的 diff 与 verified 更新说明](docs/assets/dream-diff.png)

点「预览归并」后的 diff：旧句红删线、新句绿，附受影响文件与 verified 更新说明；逐行改写同样适用于版本号/日期/价格/IP 与主机名冲突（`kind` 随值与类型变化）。

### 记忆问答

![记忆问答：mode 徽标、冲突提示与引用出处列表](docs/assets/ask.png)

问「本地端口到底是 11434 还是 8080？」→ 顶部徽标标明 `mode: extractive 摘录式` 与降级原因 → 冲突提示给出 preferred（verified 较新）与被取代条目 → 引用出处列表带路径、标题链、layer、保鲜与 verified 徽标（此图未配置 LLM，走摘录式降级；配置 `MEMLAYERS_LLM_*` 后同一位置显示 `mode: llm 生成`）。

### 移动端

![移动端 390px 宽单列布局](docs/assets/mobile.png)

390px 视口下单列排布不溢出。

![记忆问答 390px 单列不溢出](docs/assets/ask-mobile.png)

390px 视口下问答区单列排布、长路径与冲突组徽标换行不溢出。

## 四层记忆

| 层 | 角色 | 特点 |
|---|---|---|
| L0 KERNEL | 每次启动必读的核心事实 | 有字符上限，逼着取舍 |
| L1 VAULT | 结构化长期记忆 | 按主题分目录，带 frontmatter |
| L2 INDEX | 索引与摘要 | 快速定位，不存全文 |
| L3 ARCHIVE | 归档 | 过期/被替代的条目沉底，不删除 |

每条记忆带 `verified` 日期，保鲜状态用时现算、不落盘存状态；易腐值只记查法不记值。

## 快速开始

需要 Python 3.12+。克隆、装依赖、启动，另开终端建索引并提问：

```bash
git clone https://github.com/muotisi661/MemLayers.git
cd MemLayers

# 建虚拟环境并装依赖（版本已锁在 requirements.txt / pyproject.toml）
python -m venv .venv
.venv\Scripts\activate            # Windows；Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# 可选：音视频摄入（yt-dlp + faster-whisper，另需 PATH 里有 ffmpeg 或用 MEMLAYERS_FFMPEG 指路径）
# pip install -e ".[media]"

# 可选：接入 OpenAI 兼容本地模型；不设则 /ask 自动摘录式降级
export MEMLAYERS_LLM_BASE_URL="http://127.0.0.1:8080/v1"
export MEMLAYERS_LLM_MODEL="<model-name>"
# export MEMLAYERS_LLM_API_KEY="<optional-api-key>"

# 一条命令启动（默认 127.0.0.1:8000，可用 MEMLAYERS_HOST / MEMLAYERS_PORT 覆盖）
python -m backend.app
```

另开一个终端：

```bash
# 建检索索引（首次全量，之后按文件 hash 增量重建）
curl -X POST http://127.0.0.1:8000/index/rebuild

# 提问（先建索引，否则 /ask 返回 400 提示先建索引）
curl -X POST http://127.0.0.1:8000/ask \
  -H "Content-Type: application/json" \
  -d '{"q": "本地端口到底是 11434 还是 8080？", "k": 5}'
```

启动后打开 `http://127.0.0.1:8000` 即见可视化前端（单页、无构建、无外部 CDN，离线可开）；`http://127.0.0.1:8000/docs` 看 OpenAPI；`GET /health` 是连通性探针。

实测：仓库自带 `sample-vault/` 共 14 文件 / 15 chunk，`POST /index/rebuild` 首次全量约 1.2 s；未配置 LLM 时 `/ask` 返回 `mode: extractive` 与 5 条引用，并给出冲突提示与 preferred 条目。

> Windows 下在 git-bash 里用 `-d` 内联中文 JSON 可能报 `There was an error parsing the body`，把请求体写成 UTF-8 文件后用 `--data-binary @ask.json` 发送即可。

## 评估结果

两套评估并列：**公开评估集 v1.1**（32 题，可复现）与**真实笔记库私有集**（20 题，仅公布聚合数字，题目与条目不进仓）。完整数据、逐题口径与阈值依据见 [`docs/eval-log.md`](docs/eval-log.md)。

### 公开集 v1.1（32 题 = 事实 12 / 跨篇 8 / 冲突 7 / 无依据 5，基准日 2027-01-01）

命令：`python eval/run_eval.py --date 2027-01-01 --calibrate --json eval/results/m9-semantic-profile.json`
配置快照：RRF k=30 / 保鲜降权 fresh 1.0 · aging 0.9 · stale 0.85 · missing 1.0 / coverage_min 0.65 / hybrid 分数阈值 0.048 / keyword 0.027 / vector 距离 0.558 / bge-small-zh-v1.5 512 维 / 14 文件 15 chunk。

| 模式 | Recall@5 | 全体命中率 | 引用正确率 | 冲突处理正确率 | 无依据拒答率 | p50 延迟(ms) |
|---|---|---|---|---|---|---|
| keyword（纯 BM25） | 0.9259 | 0.8889 | 0.8889 | 1.0 | 1.0 | 4.56 |
| hybrid | **0.9444** | **0.9259** | **0.9259** | 1.0 | 1.0 | 9.79 |
| vector | **0.9444** | **0.9259** | **0.9259** | 1.0 | 1.0 | 9.52 |

27 道支持题 0 误拒；未全命中题号为排序问题（keyword F12/X13/X19，hybrid/vector F12/X19），不在问答层范围。旧 30 题子集同口径复跑无回退（依次为 Recall@5 / 全体命中率 / 引用正确率：keyword 0.92 / 0.88 / 0.88、hybrid 0.94 / 0.92 / 0.92、vector 0.94 / 0.92 / 0.92；拒答 1.0、冲突 1.0）。

### 真实库私有集（20 题 = 事实 8 / 跨篇 5 / 冲突 3 / 无依据 4，仅聚合）

样本池 50 篇（库内 57 篇 Markdown，剔除 README/meta/凭据形状命中后为 50 篇），只读快照，927 chunk / 53 文件，配置同公开集，基准日 2027-01-01。

| 模式 | Recall@5 | 全体命中率 | 引用正确率 | 冲突处理正确率 | 无依据拒答率 | p50 延迟(ms) |
|---|---|---|---|---|---|---|
| keyword（纯 BM25） | 0.9062 | 0.8125 | 0.5625 | 1.0 | 0.75 | 18.27 |
| hybrid | 0.875 | 0.75 | 0.625 | 1.0 | 1.0 | 24.21 |
| vector | 0.7812 | 0.6875 | 0.3125 | 1.0 | 0.75 | 23.67 |

如实说明：

- **keyword 的 Recall@5 最高（0.9062），但无依据拒答率只有 0.75**（1 题漏拒，`library_coverage=0.7778` 高于 0.65 且分数未触发阈值）；vector 同样是 0.75。调高覆盖率阈值会误拒公开支持题 X13（0.7143）、调低 vector 距离会误拒公开 F04（0.558），所以阈值不为好看数字硬调，两边分布数字都记在 eval-log。
- **冲突正确率三模式 1.0** 靠的是命中一方时把另一方以 `conflict_supplement=true` 补到结果末尾（`score=0`，不计 Recall@5 与引用正确率，不占 top-k 名额）——不是把它算进排名。
- **语义画像预计算进索引**：条目语义画像（主题词 / 具名键 / 正负从句）在增量建索引时落库 `semantic_profiles` 表，查询直接读库比对、不再扫条目正文；私有库 p50 回到 18.27 / 24.21 / 23.67 ms（keyword / hybrid / vector，语义冲突检测引入前为 12.09 / 27.1 / 22.5 ms，引入后未优化前为 50.24 / 63.79 / 65.23 ms），公开样本库 4.56 / 9.79 / 9.52 ms；旧索引缺画像表时查询降级现算不报错，下次增量重建自动补建。
- 私有集的关键词/向量引用正确率明显低于公开集（0.5625 / 0.3125），真实库标题链更深、单篇长度方差更大，属于当前已知短板。

## REST 接口一览

设了 `MEMLAYERS_TOKEN` 时以下路由（除 `/health`）都要求 `Authorization: Bearer <token>`。

| 接口 | 用途 |
|---|---|
| `GET /health` | 连通性探针（免鉴权） |
| `GET /layers` | 四层概览（L0 含 KERNEL/user 子项配额与合计占用率） |
| `GET /memories?layer=L1` | 条目列表（id/title/tags/verified/freshness） |
| `GET /memories/{id}` | 条目详情（含 content/path/warnings） |
| `GET /freshness?at=YYYY-MM-DD` | 时间轴保鲜现算 |
| `POST /ingest` | 摄入建任务（`url`/`text`/`media_file` 三选一；文本/网页档同步返回 `pending`，音视频档后台线程异步执行立即返回 `running` + `current_stage`，默认不落盘） |
| `GET /ingest?status=pending` | 任务列表（`running`/`pending`/`approved`/`discarded`/`failed`；`running` 带 `current_stage`/`elapsed_ms`） |
| `GET /ingest/{id}` | 任务详情/进度轮询（`running` 看 `current_stage`/`stages`/`elapsed_ms`；完成后 `draft` + `precheck`；失败 `error` 带降级提示） |
| `POST /ingest/{id}/approve` | 审核通过：写锁内走 `run_feed` 落沙盒，落盘成功后自动对受影响文件增量同步检索索引，返回回执 |
| `POST /ingest/{id}/discard` | 丢弃待审任务（不写记忆库） |
| `POST /feed` | 投喂判定（规则引擎 v1，`apply=true` 才写入沙盒；写入成功后自动增量同步检索索引，返回 `index_sync`） |
| `POST /dream/preview` | 归并预览（冲突改写 diff，不落盘） |
| `POST /dream/apply` | 应用归并到沙盒副本（可带 `expected` 指纹防状态漂移；改写成功后自动增量同步检索索引） |
| `GET /sandbox` | 沙盒状态 |
| `POST /sandbox/reset` | 清空沙盒并从源重新复制 |
| `POST /index/rebuild` | 检索索引增量重建（按文件 hash 只重算变更篇；返回 chunk 数、耗时、模型名、维度、跳过数；成功后清除 dirty 标记） |
| `GET /search?q=&k=&mode=` | 三模式检索（`hybrid`/`vector`/`keyword`；RRF k=30、stale 0.85、冲突标注、`low_confidence`；检索前若索引 dirty 会先自动增量刷新） |
| `POST /ask` | 问答后端（内部走 hybrid 检索；返回 `answer`/`citations`/`conflict`/`low_confidence`/`mode`；LLM 未配置或失败时摘录式降级；检索前若索引 dirty 会先自动增量刷新） |

### 写后索引自动增量同步（优化段4+5）

写路径（`POST /feed`、`POST /dream/apply`、`POST /ingest/{id}/approve`，以及 MCP 的 `feed_memory` / `dream_apply`、CLI 的 `approve`）完成后自动对受影响文件做**单文件增量索引更新**：只重解析并重算这几篇的 chunk、向量与语义画像（`semantic_profiles`），其余文件不动，无需再手动 `POST /index/rebuild` 就能检索到新内容。返回体新增 `index_sync` 字段：`status=updated` 时带 `rebuilt_files`/`rebuilt_chunks`/`changed_paths` 等增量结果；索引尚未建立时 `status=skipped`（不顺手全量建库，仍需手动 `POST /index/rebuild`）。增量失败**不回滚写入**：`status=dirty` + 明确 `error`，`warnings` 同步提示，并把受影响路径写入索引同级 `<index>.dirty` 标记文件；之后每次 `/search`、`/ask`（含 MCP `search_memories` / `ask_memory`）检索前检测到 dirty 会先按标记路径自动刷新，成功即清除标记，刷新仍失败则返回明确错误并保留标记，直到修复后重试或手动 `POST /index/rebuild`（成功会清除标记）。

### 检索与问答口径

- **融合与保鲜降权**：RRF 融合 `k=30`；保鲜降权系数 fresh `1.0` / aging `0.9` / stale `0.85` / missing `1.0` 并标注缺 verified。
- **冲突标注**：单值型（端口/版本/日期/价格/主机）与语义型（同主题同键正负对立，`conflict_kind=semantic`）。命中冲突一方而另一方不在 top-k 时以 `conflict_supplement=true` 补入结果末尾（`score=0`、不占 top-k 名额、不计 Recall@5），双方都标 `conflict_group` 与 `preferred`（verified 较新者；verified 相同以宣告停用/改动一方为准）。
- **`low_confidence` 两道判定（OR）**：① top-1 分数/距离阈值（hybrid top-1 < `0.048`、keyword top-1 < `0.027`、vector top-1 距离 > `0.558`）；② 查询覆盖率（内容字符覆盖率在返回 top-k 正文与全库正文均 < `0.65`，拦「实体命中但所问属性不在库内」的无依据题）。响应回显 `query_coverage` / `library_coverage` / `uncovered_chars` 与 `low_confidence_thresholds`。
- **`POST /ask`**：请求 `{"q": "问题", "k": 5}`（`k` 1-20，默认 5）。响应含 `answer`、`citations[]`（编号对应回答里的 `[n]`，带 `path`/`title_chain`/`layer`/`verified`/`freshness`/`stale`/`snippet`/冲突字段）、`conflict`、`low_confidence`、`mode`（`llm` / `extractive`）、`refused`/`degraded`/`degrade_reason`/`degrade_detail`。LLM 走 OpenAI 兼容 `/v1/chat/completions`，未配置或超时/非 200/空回答时摘录式降级，接口不报错、不回显密钥。`low_confidence` 时确定性拒答「不知道」并展示最接近出处（不调用 LLM）；`stale` 来源标注可能过期。

```bash
# 三模式检索示例
curl -X POST http://127.0.0.1:8000/index/rebuild
curl "http://127.0.0.1:8000/search?q=端口&k=5&mode=hybrid"

# 问答示例
curl -X POST http://127.0.0.1:8000/ask -H "Content-Type: application/json" \
  -d '{"q": "本地端口到底是 11434 还是 8080？", "k": 5}'
```

索引文件默认 `.sandbox/index.sqlite`（已 `.gitignore`），换 embedding 模型须重建。fastembed 使用 `BAAI/bge-small-zh-v1.5`（ONNX CPU，512 维，首次运行下载模型，无 PyTorch）；`sqlite-vec` 锁 `0.1.9`。

## MCP 接入（stdio；默认只读，写工具默认关闭）

MemLayers 提供 MCP server（官方 Python SDK `mcp==2.4.1`，stdio 传输），让 Claude Code、Cursor 等 MCP 客户端直接操作分层记忆库。**默认只读**：未设开关时注册五件只读工具与三类只读资源；写工具需显式设置 `MEMLAYERS_MCP_WRITE=1` 才注册；写开关不影响资源注册。

启动命令（客户端拉起时用同一条命令，不需要先启动 HTTP 服务）：

```bash
python -m backend.mcp_server
```

配置沿用现有环境变量，不新增配置文件：`MEMLAYERS_VAULT`（默认 `sample-vault/`）、`MEMLAYERS_SANDBOX_DIR`、`MEMLAYERS_INDEX_PATH`、`MEMLAYERS_LLM_*`（见「环境变量」）。默认读写都落沙盒副本，源 vault 只读；索引（默认 `.sandbox/index.sqlite`）需先用 `python -m backend.app` 启动后调一次 `POST /index/rebuild` 生成，否则检索与问答返回索引未建立的明确错误。

### 只读工具（默认注册，五件）

| 工具 | 参数 | 返回语义 |
|---|---|---|
| `search_memories` | `query`（str，必填）；`k`（int，默认 5）；`mode`（`hybrid`/`vector`/`keyword`，默认 `hybrid`） | 检索分层记忆库，返回 chunk 列表：`path`/`title_chain`/`snippet`/`layer`/`verified`/`freshness`，冲突标注 `conflict_group`/`preferred`/`conflict_with`，以及 `low_confidence`。字段与 `GET /search` 一致 |
| `ask_memory` | `question`（str，必填）；`k`（int，默认 5） | 带引用的问答：`answer`/`citations`/`conflict`/`low_confidence`/`mode`/`degraded`。字段与 `POST /ask` 一致 |
| `list_layers` | 无 | 四层概览：每层条目数与字符占用，L0 拆 `KERNEL.md` / `user.md` 子项配额与占用率。与 `GET /layers` 一致 |
| `get_memory` | `id`（str，必填；相对 vault 的路径，如 `memory/facts/local-model-port.md`） | 单条详情：`id`/`title`/`tags`/`verified`/`freshness`/`content`/`path`/`warnings`，`freshness` 按当前日期现算；不存在返回错误。与 `GET /memories/{id}` 一致 |
| `freshness_report` | 无 | 保鲜报告：每条记忆的 `verified`/`age_days`/`freshness` 与汇总计数，按当天现算。与 `GET /freshness` 一致 |

### 只读 resources（默认注册，三类）

`resources/list` 返回两个静态资源 + `resources/templates/list` 返回一个模板；内容为 JSON、与对应只读工具逐字段一致；写开关关/开都注册，均为只读、不改库：

| 资源 URI | 模板 | 内容与语义 |
|---|---|---|
| `memlayers://layers` | 静态 | 四层记忆概览：每层条目数与字符占用，L0 拆 `KERNEL.md` / `user.md` 子项配额与占用率。与 `list_layers` 工具、`GET /layers` 一致 |
| `memlayers://freshness` | 静态 | 时间轴保鲜报告：按**当前日期现算**每条记忆的 `verified`/`age_days`/`freshness` 与汇总计数，保鲜状态不落盘。与 `freshness_report` 工具、`GET /freshness` 一致 |
| `memlayers://memory/{+id}` | 模板 | 按 id（相对 vault 的路径，可直接写斜杠如 `memlayers://memory/memory/facts/local-model-port.md`，也支持 `%2F` URL 编码）读单条详情：`id`/`title`/`tags`/`verified`/`freshness`/`content`/`path`/`warnings`，`freshness` 按当前日期现算；不存在返回明确错误。与 `get_memory` 工具、`GET /memories/{id}` 一致 |

### 写工具（默认关闭；`MEMLAYERS_MCP_WRITE=1` 时工具共十一件）

未设或不为 `1`（`0`、`true` 等都算关）时 `tools/list` 仍只有五件只读工具；只有 `MEMLAYERS_MCP_WRITE=1` 才额外注册六件写工具，**合计十一件 = 只读五件 + 写工具六件**：

```json
"env": { "MEMLAYERS_MCP_WRITE": "1" }
```

| 工具 | 参数 | 返回语义与口径 |
|---|---|---|
| `feed_memory` | `text`（str，必填）；`title`（str，可选）；`apply`（bool，默认 `true`） | 投喂一条记忆，薄封装 `run_feed`，与 `POST /feed` 逐字段一致。规则引擎顺序命中即停（易腐值 → L1 facts；约束/偏好祈使 → L0 候选；流程/步骤 → L1 procedures；长文 >800 字或链接+出处 → L2 references；其余一句话事实 → L1 facts；判不了 → inbox）。只写沙盒副本；`apply=false` 只判定不落盘；L0 满时只返回挤掉建议、不自动挤也不写入 |
| `dream_preview` | `ids`（list[str]，可选；省略自动检测，显式必须正好两条条目 id） | dream 归并只读预览（不落盘、不改库）：返回 `conflict`/`mode`/`conflicts`/`rewrites`/`affected_files`/`files(diff)`/`warnings`/`fingerprint`，`applied` 恒为 `false`，与 `POST /dream/preview` 一致 |
| `dream_apply` | `expected`（str，可选，但**应当传**：`dream_preview` 返回的 `fingerprint`）；`ids`（list[str]，可选；与预览时保持一致） | dream 归并应用（与 `POST /dream/apply` 同锁同重检、逐字段一致）：在写锁内重跑冲突检测并比对 `expected`，指纹不符（预览后冲突消失/新增、目标文件被改）报错拒绝且**零改写**（对应 REST 的 `409`），需重新预览后再应用；命中才改写目标条目（原句改写 + `verified` 更新），**只写沙盒副本**。省略 `expected` 时按当前最新方案应用（兼容路径，不推荐） |
| `ingest_url` | `url`（str，必填，`http/https` 链接） | 摄入建任务（薄封装 `POST /ingest`，**不写入记忆库**）：网页链接同步完成抓取/提炼（LLM 或摘录式降级）/预检（相似/冲突只标注）→ `status=pending`；音视频链接改为后台异步执行，**立即返回任务 id、`status=running` 与 `poll` 轮询提示**（`status_url`/`interval_ms`/`hint`），轮询 `GET /ingest/{id}` 看进度、完成变 `pending` 或 `failed`。任务与候选存 `.sandbox/ingest/`。抓取失败返回中文错误（含 `stage`/`code`/`hint`）。**只建任务，不提供 approve/discard** |
| `list_pending` | 无 | 待审任务摘要列表，与 `GET /ingest?status=pending` 同字段（`id`/`status`/`title`/`mode`/`suggested_layer`/`similar_count`/`conflict_count`/`duration_ms` 等）。只读；**不提供 approve/discard** |
| `rebuild_index` | 无 | 手动增量重建/刷新检索索引（薄封装 `POST /index/rebuild`，与 REST 同字段）：按文件 sha256 只重算变更/新增篇的 chunk、向量与语义画像，索引缺失或模型/维度变化时全量重建；只操作索引文件、不改写笔记，成功后清除 dirty 标记。正常写入已自动增量同步，本工具用于外部直接改沙盒笔记、或写入回执 `index_sync.status=dirty` 且检索前自动刷新仍失败时的兜底 |

推荐流程（带指纹对账，避免预览后状态已变导致盲改）：

1. `dream_preview`（`ids` 可选）→ 核对返回的 `conflicts` / `files` diff / `affected_files`，记下 `fingerprint`；
2. 把该 `fingerprint` 原样传入 `dream_apply(expected=..., ids=...)`；
3. 若报错提示「预览后状态已变更」：说明期间库已被改动，**未改写任何文件**，重新 `dream_preview` 核对后再 apply；成功后再次 `dream_preview` 应为 `conflict=false`。

### 口径（原样透传，不二次加工）

- **冲突以 `preferred` 为准**：冲突对双命中时两条都保留，`conflict_group` 标记分组、`preferred` 指向 verified 较新者，其余为被取代条目；`ask_memory` 在回答与引用中标注该关系。
- **`low_confidence` 即拒答**：为真表示库内证据不足，`ask_memory` 确定性拒答「不知道」并附带最接近出处，**不得编造或补全**；`search_memories` 命中带 `low_confidence` 时同样只作线索。
- 无索引时报明确错误（不是空结果），先建索引再调 `search_memories` / `ask_memory`。

### 风险与边界

- **写工具是显式 opt-in**：默认五件只读，不存在误写；开启后客户端可自主投喂与归并（只落沙盒副本，源 vault 永远只读），不提供 `/sandbox/reset` 工具，删改全库仍需人工走 REST。`feed_memory` / `dream_apply` 写入成功后自动增量同步检索索引（返回 `index_sync`，失败不回滚写入、标记 dirty 并在下次检索前自动重试），工具描述已写明；`rebuild_index` 只操作索引不改笔记，仅作手动兜底。
- **批准权不交给 MCP**：`ingest_url` 只建任务（媒体链接异步，返回任务 id 与 `poll` 轮询提示）、`list_pending` 只读待审摘要（不含 `running`），二者都**不暴露 approve/discard**——是否入库必须由人在网页面板、REST `POST /ingest/{id}/approve` 或 CLI 里确认（工具描述与 server instructions 已写明）。
- **写路径共用一把锁**：`feed_memory`、`dream_apply`、`ingest_url` 与 REST/CLI 共用 `backend/write_lock.py` 的进程内可重入锁 + 沙盒目录跨进程文件锁（默认 `.sandbox/.memlayers-write.lock`，Windows `msvcrt.locking` / POSIX `fcntl.flock`）。等待超过 `MEMLAYERS_LOCK_TIMEOUT`（默认 10 秒）返回明确中文错误（REST 503 / MCP ToolError / CLI 退出码 1），不死等。

### 真客户端验收（Antigravity，2027-01-01）

维护者本机用 Antigravity 按 stdio 配置挂载 `memlayers`（默认 `sample-vault/`，索引已建），由真客户端发起三题，结果全部符合口径：

| 题目 | 实测结果 |
|---|---|
| 冲突题「本地端口到底是 11434 还是 8080？」 | 回答以 `preferred` 条目为准，给出 **8080**，并标注被取代的旧条目 |
| 无依据题（问样本库没有的字段） | `low_confidence=true`，明确回答「不知道」，不编造 |
| `freshness_report` | 分布 fresh 7 / aging 2 / stale 2 / missing 1（样本库 12 条，按当天现算） |

> 验收只针对 `sample-vault/` 虚构样本；工具返回的冲突/保鲜/拒答语义与 REST `/search`、`/ask`、`/freshness` 完全一致。

### Claude Code 配置

项目根目录 `.mcp.json`（路径与用户名均为占位符，按需替换）：

```json
{
  "mcpServers": {
    "memlayers": {
      "command": "<venv 内 python 的绝对路径，如 /path/to/MemLayers/.venv/bin/python>",
      "args": ["-m", "backend.mcp_server"],
      "cwd": "<MemLayers 仓库路径，如 /path/to/MemLayers>",
      "env": {}
    }
  }
}
```

默认 `env` 留空即用仓库自带的 `sample-vault/`。**指向真实记忆库时须显式配置**（`sample-vault/` 只是演示样本）：

```json
"env": { "MEMLAYERS_VAULT": "<你的真实 vault 绝对路径>" }
```

> 提醒：MCP 侧默认只有只读工具（`MEMLAYERS_MCP_WRITE=1` 才多六件写工具，且只写沙盒副本）；指向真实库前请确认该目录无其它写入方，用 `MEMLAYERS_INDEX_PATH` 指向独立索引文件可避免与演示索引混用。开启写工具后用 `MEMLAYERS_SANDBOX_DIR` 指向真实库的沙盒副本，源 vault 不会被改写。

### Cursor 配置

`~/.cursor/mcp.json`（全局）或项目 `.cursor/mcp.json`（仅本项目），结构与 Claude Code 相同：

```json
{
  "mcpServers": {
    "memlayers": {
      "command": "<venv 内 python 的绝对路径>",
      "args": ["-m", "backend.mcp_server"],
      "cwd": "<MemLayers 仓库路径>",
      "env": {
        "MEMLAYERS_VAULT": "<你的真实 vault 绝对路径；留空则用仓库自带 sample-vault>"
      }
    }
  }
}
```

### stdio 说明

- 客户端通过 stdio 直接拉起子进程，协议消息只走 stdout，日志全部走 stderr（无启动横幅、无 `print`），不要在同一终端手动交互运行。
- 依赖已锁在 `requirements.txt` / `pyproject.toml`（`mcp==2.4.1`），先 `pip install -r requirements.txt` 再配置客户端。
- 环境变量不会继承客户端的 shell：`MEMLAYERS_*` 要写进配置的 `env` 块，路径用绝对路径（`cwd` 依客户端而异）。
- 若配了 `MEMLAYERS_LLM_*`，`ask_memory` 走 LLM 生成；未配或调用失败时自动摘录式降级（`mode=extractive`），与 REST 一致。

## 摄入流水线（先审后入）

摄入是 feed 的上游：建任务 → `pending` 待审 → 人工 `approve` 才落沙盒（`discard` 只改状态）。REST、CLI、MCP 三处入口口径一致，**批准权始终留给人**。

```bash
# 1）文本摄入（未配 LLM 时摘录式降级 mode=extractive；默认 pending 不落盘）
curl -X POST http://127.0.0.1:8000/ingest -H "Content-Type: application/json" \
  -d '{"text": "本地模型服务端口改为 9999，客户端需要同步更新连接地址。"}'

# 2）网页摄入（标准库抓取抽正文；2MB / 2 万字符上限）
curl -X POST http://127.0.0.1:8000/ingest -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/article", "title": "可选标题"}'

# 3）看待审列表与任务详情
curl "http://127.0.0.1:8000/ingest?status=pending"
curl http://127.0.0.1:8000/ingest/<task-id>

# 4）审核通过落沙盒（或丢弃）
curl -X POST http://127.0.0.1:8000/ingest/<task-id>/approve
curl -X POST http://127.0.0.1:8000/ingest/<task-id>/discard
```

口径：

- **任务字段**：`id`/`status`（`running`（后台执行中）→`pending`（待审）/`failed`，`pending`→`approved`/`discarded`）/`execution`（文本/网页档 `sync`，音视频档 `async`）/`current_stage`/`worker_pid`（running 期间）/`source`/`draft`/`precheck`/`approval`/`discard`；任务 JSON 存 `.sandbox/ingest/`，不进 `sample-vault/`。
- **异步摄入（音视频档）**：`POST /ingest` 只做输入校验并立即返回 `status=running`、`current_stage`（首阶段 `download`）与 `worker_pid`；下载→抽音频→转录→提炼→预检在后台线程（标准库 `threading`，无外部队列依赖）执行，每阶段起止实时写进任务 JSON（`stages[]` 的 `running` 占位→`done`/`failed`，`current_stage` 同步更新），`GET /ingest/{id}` 轮询可见 `stages` 与实时 `elapsed_ms`，完成后自动转 `pending` 或 `failed`。进程重启/工作线程丢失的 `running` 任务不再假装在跑：启动时 `recover_stale_tasks()` 与读取路径都会把它标 `failed`（`error.code=interrupted`、`stage` 为最后阶段、`running` 阶段改 `failed`）；文本/网页档仍同步执行（`execution=sync`），行为与旧版一致。
- **提炼**：LLM 走现有 `MEMLAYERS_LLM_*`，产出候选 `title`/`points`/`source`/`suggested_layer`/`content`；未配置、调用失败或返回非法 JSON 时降级摘录式（标题 + 首段 + 来源链接），`mode` 标明 `llm` 或 `extractive`，错误详情不回显密钥。`suggested_layer` 只是建议，approve 仍按 `/feed` 规则引擎判定落点。
- **预检**：候选与现有库 hybrid 检索比对（索引自动增量刷新），`similar` 给已有相似条目路径 + 分数（阈值 `0.048`，与 `low_confidence` hybrid 阈值同源），`conflicts` 标同主题不同值候选（端口/版本/日期/价格/主机，复用 dream 自动口径，`topic` 为值类型）；**只标注不拦截**，索引/模型不可用时预检降级说明原因，不阻断建任务。
- **抓取**：仅 `http/https` 网页，2MB / 2 万字符上限；失败（非法协议、HTTP 错误、网络、体积、非 HTML/音视频/二进制、抽不到正文）返回明确中文错误与降级建议——音视频指向媒体链路，其他给 `text` 模式降级提示，不静默。
- **安全**：`/ingest*` 纳入可选 Bearer 鉴权；approve 与 discard 持全局写锁；未落盘（如 L0 满）返回 `409` 且任务保持 `pending`；`failed` 任务 409 拒绝 approve/discard。

### 音视频（yt-dlp 下载 + 本地 ASR 转录 + 降级三档）

可选依赖（不进核心依赖，未装时音视频链路明确报缺依赖，文本/网页摄入照常）：

```bash
pip install -e ".[media]"          # 等价于 pip install -r requirements-media.txt
# 另需系统 PATH 里有 ffmpeg（或用 MEMLAYERS_FFMPEG 指路径）
# 依赖锁版本：yt-dlp==2026.12.12、faster-whisper==1.2.1、av==16.1.0
```

- **下载段**：yt-dlp 只走默认参数，**不带 cookie、不自动登录、不做反爬对抗**。
- **抽音频**：ffmpeg 转 16kHz 单声道 PCM WAV。
- **ASR**：faster-whisper `1.2.1` 本地推理（`av` 锁 `16.1.0`：faster-whisper 1.2.1 调 `av.open(metadata_errors=...)`，PyAV 19 已移除该参数，不锁会直接 `TypeError`）。默认档 `large-v3`（官方 HF `Systran/faster-whisper-large-v3`，默认锁 revision，`MEMLAYERS_ASR_REVISION` 可覆盖），设备默认 `cpu` + `int8`（6GB 显存放不下 large-v3；`MEMLAYERS_ASR_DEVICE=cuda` + `MEMLAYERS_ASR_COMPUTE_TYPE=int8_float16` 可覆盖，实际档位如实写进任务）。转录带时间戳：`transcript.txt` 每行 `[mm:ss.s -> mm:ss.s] 文本`，`transcript.json` 保留全量 segments。
- **流程接入**：`POST /ingest {"url": "..."}` 命中音视频（URL 后缀 `.mp4/.m4a/.mp3/…` 或视频站点 douyin/youtube/bilibili/…），或网页响应 `audio/*`/`video/*` 时自动走媒体链路；转录文本进入现有提炼（LLM / 摘录式降级）→ 预检（similar/conflict 只标注）→ 待审 `pending`，**默认不落盘**，`approve` 才写沙盒。
- **状态与耗时（真异步，不假装实时）**：媒体档 `execution=async`，`POST /ingest` 立即返回 `status=running`，`stages[]` 逐阶段实时记录 `name/status/duration_ms/detail`（`download`/`audio_extract`/`transcribe`/`refine`/`precheck`，`running` 占位→`done`/`failed`；本地文件投喂的 `download` 为 `skipped`），`GET /ingest/{id}` 轮询 `current_stage` 与实时 `elapsed_ms`，完成转 `pending`/`failed`；任务顶层 `duration_ms` 为总耗时。`media.asr` 记录实际档位与速度（`model`/`model_revision`/`device`/`compute_type`/`language`/`segment_count`/`chars`/`transcribe_s`/`audio_duration_s`/`speed_x_realtime`）。文本/网页档 `execution=sync`。
- **降级三档**：
  1. 自动抓取失败（反爬/登录态/链接失效/不支持）：网页档同步返回 `422`/`502` 与中文错误；媒体档先返回 `running` 任务，失败后轮询 `GET /ingest/{id}` 得 `status=failed` + `error` 对象：`stage`、`code`（`cookies_required`/`unsupported_url`/`not_found`/`blocked`/`timeout`/`missing_dependency`…）、`message`（中文原因）、`hint`（提示改用 `text` 模式粘贴转录文本，或把文件放进 `.sandbox/ingest/inbox/` 用 `media_file` 投喂），`stages` 保留失败阶段；
  2. 手动投喂：`POST /ingest {"text": "..."}`，或 `POST /ingest {"media_file": "文件名"}`（只收 inbox 内纯文件名 + 音视频后缀，拒绝路径穿越，跳过下载直接抽音频转写）；
  3. 失败留档：媒体链路失败落一条 `status=failed` 任务（`error.stage/code/message/hint` + 已执行阶段耗时），`GET /ingest?status=failed` 可查，**不静默丢弃**。
- **沙盒与安全**：媒体文件、16k wav、`transcript.txt/json` 只落 `.sandbox/ingest/media/<task_id>/`，不进源 vault；错误详情脱敏（URL 查询串/签名、密钥不回显）。

实测（2027-01-01 同步版数据，Windows + RTX 4050 Laptop 6GB + 16 线程 CPU；现媒体档异步，失败/进度改由轮询 `GET /ingest/{id}` 查看；验收素材为维护者提供的抖音技术视频，时长 235.0s）：

- 链接直投 yt-dlp：抖音要求新鲜 Cookie（`Fresh cookies (not necessarily logged in) are needed`）→ `422` + `cookies_required` + failed 任务，`hint` 指向 `text`/`media_file`；
- 素材音频走全链：yt-dlp 下载 0.9s → ffmpeg 抽音频 0.3s → faster-whisper `large-v3` CPU `int8` 转写 227.7s / 235.0s ≈ **1.03× 实时**（137 段、1363 字）→ refine 13.7s（本地 LLM 返回非 JSON，按既有口径摘录式降级）→ 预检 0.5s（4 相似 / 2 冲突只标注不拦截）：任务 `pending` 只进待审，未落盘。

### 待审入口：前端 / CLI / MCP

前端页面「投喂判定」下方有「摄入待审」玻璃面板：待审卡片展示标题、候选要点、来源、mode 徽标（`llm` / `extractive` 并带 `degrade_reason`）、建议层级、相似与冲突标注、阶段耗时；运行中（`running`）任务显示蓝色进度卡片（当前阶段 + 已用耗时 + 阶段进度），面板每 1.5s 轮询 `GET /ingest/{id}`，全部完成后自动刷新为待审/失败卡片并提示；「确认入库」→ `POST /ingest/{id}/approve`，「丢弃」→ `POST /ingest/{id}/discard`；`failed` 任务不隐藏，红色卡片展示错误码、失败阶段、原因与降级提示；390px 窄屏单列不溢出。

CLI（`python -m backend.ingest_cli`，直连后端逻辑、不经 HTTP，退出码 0/1）：

```bash
python -m backend.ingest_cli list                      # 待审列表（默认 pending）
python -m backend.ingest_cli list --status failed      # approved/discarded/failed/all
python -m backend.ingest_cli show <task_id>            # 要点/来源/预检/阶段耗时/失败原因/回执
python -m backend.ingest_cli approve <task_id>         # 确认入库（落沙盒副本）
python -m backend.ingest_cli discard <task_id>         # 丢弃（只改状态）
python -m backend.ingest_cli list --status running         # 也支持 running（显示当前阶段与已用耗时）
python -m backend.ingest_cli add "<url 或 文本>" [--title 标题] [--wait]   # 媒体任务异步，--wait 等完成
```

MCP 侧仅写开关打开时注册 `ingest_url` / `list_pending` 两件，**不暴露 approve/discard**（详见「MCP 接入」）。

## dream 归并

`POST /dream/preview` 归并预览：输入两条冲突条目 id（`{"ids": ["kernel/KERNEL.md", "memory/facts/local-model-port.md"]}`），省略 `ids` 则自动检测样本库冲突对；返回旧句→新句改写 diff、受影响文件与 `fingerprint`，**不落盘**。改写口径是改写原句不留补丁（旧值整句更新），并把目标条目的 `verified` 更新为两者较新日期。

冲突判定覆盖同主题同类型「单值对单值」的可判定值：端口、版本号（`版本 v1.2.0` / `1.2.0`）、日期（`截止日期：2027-01-31` / `2027年2月1日`）、价格/金额（`¥199/月` / `2500 元/年`）、IP/主机名（IPv4 字面量、`主机 api.example.com`）；主题词重合 ≥2 且归一化后值不同才判冲突，同义写法（`¥199/月` = `199 元/月`）不误报，正文裸日期/小数/容量数字/同类型多值不收（宁漏勿错杀）。另有只读语义冲突检测（同主题同具名键正负对立），字段 `conflicts[].kind` / `rewrites[].kind` 为 `port`/`version`/`date`/`price`/`host`，语义冲突为 `semantic`。

`POST /dream/apply` 应用归并：把预览改写写入沙盒副本，返回回执（`changed_files`、改后片段 `after_snippet`）；`POST /sandbox/reset` 一键恢复样本原件。**apply 前冲突重检**：请求体可带 `expected`（预览返回的 `fingerprint`），apply 在写锁内重新跑冲突检测后比对指纹，预览后状态已变（冲突消失/新增、目标文件被改）返回 `409` 拒绝并说明当前冲突状态，不改写任何文件；须重新预览后再应用。省略 `expected` 时按当前最新方案应用（兼容旧调用）。

```bash
# 1）预览（自动检测冲突对）：只看 diff，不改文件
curl -X POST http://127.0.0.1:8000/dream/preview -H "Content-Type: application/json" -d "{}"

# 2）应用（只写沙盒）
curl -X POST http://127.0.0.1:8000/dream/apply -H "Content-Type: application/json" -d "{}"
# 复核：KERNEL 不再含 11434，已改为 8080
curl http://127.0.0.1:8000/memories/kernel/KERNEL.md

# 3）重置沙盒，恢复样本原件
curl -X POST http://127.0.0.1:8000/sandbox/reset
```

## 前端页面功能一览

打开 `http://127.0.0.1:8000` 后，从上到下依次是：

- **顶部状态行**：沙盒模式提示（所有写入只落 `.sandbox/vault`，样本原件不改）。
- **hero 记忆总量**：条数 / 字符数，由 `GET /layers` 现算。
- **四层玻璃板**：L0/L1/L2/L3 各层的职责、条目数、字符量与 L0 双配额条（KERNEL 2200 / user 1375）；点击玻璃板可按层筛选下方条目表（再点取消）。
- **保鲜时间轴**：拖动日期滑杆（-30 ~ +180 天）调 `GET /freshness?at=`，条目档位（新鲜/临期/过期/缺 verified）与四档计数随基准日现算。
- **记忆条目与详情**：表格展示标题/路径/标签/verified/保鲜，点击行展开正文与 warnings。
- **投喂判定**：输入一句话或点四类示例（易腐/约束/流程/判不了）→「判定」调 `POST /feed` 只给结论不落盘 →「写入沙盒」才落盘 →「重置沙盒」调 `POST /sandbox/reset` 恢复初始。
- **摄入待审**：待审卡片、确认入库/丢弃、failed 卡片错误码与降级提示（见「摄入流水线」）。
- **dream 归并**：点「预览归并」调 `POST /dream/preview` 显示 diff →「应用到沙盒」调 `POST /dream/apply` 只写沙盒并刷新四层板/条目表/保鲜计数 → 再次预览应显示无冲突 → 重置沙盒后冲突对恢复。
- **记忆问答**：输入问题或点三题示例（冲突 / 流程 / 无依据）→「提问」调 `POST /ask`，展示回答、`mode` 徽标（`llm` 生成 / `extractive` 摘录式降级）、引用出处列表（编号 + 标题链 + 路径 + layer + 保鲜档位 + verified 徽标）、冲突提示、`low_confidence` 时的「不知道」态与降级原因；「重建索引」按钮调 `POST /index/rebuild`。
- **移动端与无障碍**：390px 宽单列不溢出；键盘焦点可见；尊重 `prefers-reduced-motion`。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MEMLAYERS_VAULT` | `sample-vault/` | 源 vault（只读原件，任何写接口都不碰） |
| `MEMLAYERS_SANDBOX_DIR` | `.sandbox/vault/` | 沙盒副本目录（已 `.gitignore`） |
| `MEMLAYERS_HOST` / `MEMLAYERS_PORT` | `127.0.0.1` / `8000` | 监听地址 |
| `MEMLAYERS_TOKEN` | 未设（不鉴权） | 可选访问令牌；设定后 API 要求 `Authorization: Bearer <token>`，`/health` 豁免 |
| `MEMLAYERS_INDEX_PATH` | `.sandbox/index.sqlite` | 检索索引单文件 SQLite（落沙盒目录，已 `.gitignore`） |
| `MEMLAYERS_INGEST_DIR` | `.sandbox/ingest/` | 摄入任务与候选 JSON 目录（沙盒同级，不进源 vault，已 `.gitignore`） |
| `MEMLAYERS_INGEST_TIMEOUT` | `10` | 网页抓取超时秒数（`url` 摄入） |
| `MEMLAYERS_INGEST_INBOX` | `.sandbox/ingest/inbox/` | 本地媒体投喂目录（`media_file` 只收此目录内纯文件名） |
| `MEMLAYERS_ASR_MODEL` | `large-v3` | ASR 模型档位（可填本地模型目录路径）；默认从官方 HF `Systran/faster-whisper-large-v3` 锁 revision 拉取 |
| `MEMLAYERS_ASR_REVISION` | 按档位锁 commit | 覆盖模型 revision（默认值见 `backend/media.py`） |
| `MEMLAYERS_ASR_DEVICE` / `MEMLAYERS_ASR_COMPUTE_TYPE` | `cpu` / `int8` | 推理设备与量化（6GB 显存放不下 large-v3 时的默认档；可设 `cuda` + `int8_float16`） |
| `MEMLAYERS_ASR_LANGUAGE` | `auto` | 转写语言（`auto` 自动检测，或 `zh` 等） |
| `MEMLAYERS_ASR_CPU_THREADS` | `0`（自动） | CPU 线程数 |
| `MEMLAYERS_ASR_DOWNLOAD_ROOT` | 未设 | 模型下载根目录（HF 缓存目录） |
| `MEMLAYERS_FFMPEG` | PATH 里的 `ffmpeg` | 抽音频用的 ffmpeg 可执行文件路径 |
| `MEMLAYERS_LLM_BASE_URL` | 未设（摘录式降级） | 问答/摄入 LLM 地址（OpenAI 兼容，如 `http://127.0.0.1:8080/v1`）；与 MODEL 同时设置才启用 |
| `MEMLAYERS_LLM_MODEL` | 未设（摘录式降级） | 问答/摄入 LLM 模型名 |
| `MEMLAYERS_LLM_API_KEY` | 未设（不发鉴权头） | 可选；设置后以 `Authorization: Bearer <key>` 调用 LLM |
| `MEMLAYERS_LLM_TIMEOUT` | `60` | 可选；LLM 请求超时秒数 |
| `MEMLAYERS_MCP_WRITE` | 未设（关闭） | 仅 `1` 时注册六件 MCP 写工具（工具共十一件） |
| `MEMLAYERS_LOCK_TIMEOUT` | `10` | 跨进程写锁等待超时秒数（超时返回明确错误，不死等） |
| `MEMLAYERS_LOCK_FILE` | `.sandbox/.memlayers-write.lock` | 跨进程写锁文件（默认沙盒目录同级，reset 不误删） |

## 沙盒与读写口径

- 启动时把源 vault 复制到沙盒目录；**所有只读接口（`/layers`、`/memories`、`/memories/{id}`、`/freshness`）统一读沙盒**，写接口只写沙盒，样本源 `sample-vault/` 永不被改写。
- `POST /sandbox/reset` 一键清空沙盒并从源重新复制，reset 后沙盒即样本原件；`GET /sandbox` 看沙盒状态。
- `POST /feed` 投喂判定（规则引擎 v1）：返回判定层级 + 理由 + 目标路径建议；`apply=true` 才写入沙盒。规则顺序：易腐值 → 约束/偏好（L0 候选，满时只给挤掉建议不自动挤）→ 流程/步骤 → 长文/资料 → 一句话事实 → 判不了进 inbox。
- **跨进程写锁**：所有写路径（REST `/feed`、`/dream/*`、`/ingest/{id}/approve|discard`，MCP 写工具，CLI `approve|discard`）共用 `backend/write_lock.py` 的进程内 `RLock` + 沙盒目录文件锁（`.sandbox/.memlayers-write.lock`，Windows `msvcrt.locking` / POSIX `fcntl.flock`）；等待超过 `MEMLAYERS_LOCK_TIMEOUT`（默认 10 秒）抛明确中文错误（REST 503、MCP ToolError、CLI 退出码 1），不会无限阻塞。

## 安全说明

- **默认仅本机可用**：服务默认只监听 `127.0.0.1`，不设 token 时所有接口对回环地址开放，适合本地个人使用与演示。
- **暴露到网络必须设 token**：把 `MEMLAYERS_HOST` 设为非 loopback 地址（如 `0.0.0.0` 或局域网 IP）前，必须设置 `MEMLAYERS_TOKEN`；否则 `python -m backend.app` 会直接打印错误并拒绝启动（退出码 2）。
- **设了 token 之后**：所有 API 路由（`/layers`、`/memories`、`/freshness`、`/feed`、`/dream/*`、`/sandbox*`、`/index/*`、`/search`、`/ask`、`/ingest*`）要求请求头 `Authorization: Bearer <token>`，缺失或错误返回 `401`（带 `WWW-Authenticate: Bearer`）。静态页面 `/` 与 `GET /health` 保持豁免；前端从 `localStorage` 的 `memlayers_token` 读取 token 并带上请求头，首次遇到 `401` 会弹窗让填入并记住（刷新生效）。命令行调用示例：

  ```bash
  export MEMLAYERS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  python -m backend.app
  curl -H "Authorization: Bearer $MEMLAYERS_TOKEN" http://127.0.0.1:8000/layers
  # 不带对头会得到 401；/health 与 / 不需要令牌
  ```

- **token 生成建议**：用密码学安全随机数生成，至少 32 字节熵，例如

  ```bash
  python -c "import secrets; print(secrets.token_urlsafe(32))"   # 推荐
  openssl rand -base64 32                                        # 备选
  ```

  不要把真实 token 写进代码、文档或提交历史；用环境变量或本地 `.env`（已 `.gitignore`）注入。token 只保存在浏览器 `localStorage`，请勿在共享终端登录。
- **沙盒隔离**：一切写入只落 `.sandbox/`（副本、摄入任务、媒体产物、索引、锁文件），源 vault 只读；`sample-vault/` 演示数据为虚构样本。
- **注意事项**：
  - 启动闸门读取的是 `MEMLAYERS_HOST` 环境变量；若改用 `uvicorn backend.app:app --host 0.0.0.0` 绕过 `python -m backend.app`，闸门不会生效，请自行同时设置 `MEMLAYERS_TOKEN`（或一并设 `MEMLAYERS_HOST`）。
  - `/docs` 与 `/openapi.json` 只暴露接口描述，不包含记忆数据，未纳入令牌保护。
  - 需要 HTTPS 时请放在反向代理（Nginx/Caddy 等）后终止 TLS，Bearer token 在明文 HTTP 上可被链路抓包。
  - MCP 写工具默认关闭，批准入库不进 MCP（不暴露 approve/discard），`ingest_url` 只建任务（媒体链接异步返回任务 id 与 `poll` 轮询提示，网页档同步 `pending`）。

## 路线图与已知限制（v0.5.0）

路线图：

- **第一期 · 记忆层可视化**（已完成）：四层流转、保鲜衰减时间轴、dream 归并 diff、投喂判定交互 —— 单页前端收口（静态托管 + 四层玻璃板 + 时间轴筛选 + 投喂闭环 + dream 演示）
- **第二期 · 本地 RAG 问答**（已完成）：切分索引 + 混合检索（RRF k=30）+ 保鲜降权 + 单值与语义冲突标注 + 冲突对补入 + 覆盖率拒答 + `/ask` 问答与前端问答区 + 公开评估集 v1.1（hybrid/vector Recall@5 0.9444、冲突 1.0、拒答 1.0）+ 真实库私有集 20 题聚合评估
- **第三期 · 内容摄入流水线**（已完成）：文本/网页/音视频（yt-dlp + faster-whisper）→ 提炼（LLM / 摘录式降级）→ 预检（相似/冲突只标注）→ `pending` 待审 → 人工 approve；前端待审区、CLI、MCP（仅建任务与看待审）三处入口
- **下一阶段候选**（未排期）：引用正确率提升；扩充真实库评估与阈值复核

已知限制：

- **抖音链接需 Cookie**：链接直投常被 Cookie 墙拦下（`cookies_required`），不抓 cookie、不自动登录、不做反爬对抗，请走降级路径手动投喂（`text` 或 `media_file`）。
- **ASR CPU 约 1× 实时**：本地 faster-whisper `large-v3` 默认 CPU `int8`（6GB 显存放不下），长音频仍耗时长（实测 235s 音频 ≈ 227.7s）；媒体档已改后台异步（`execution=async`），POST 立即返回 `running`，轮询 `GET /ingest/{id}` 看阶段进度；文本/网页档仍同步。
- **approve 不暴露给 MCP**：MCP 只有 `ingest_url` / `list_pending`，批准入库必须由人在网页面板、REST 或 CLI 确认；媒体任务在后台线程执行，进程重启会把遗留 `running` 任务标 `failed`（`interrupted`），不会自动续跑。
- **写后索引同步以已有索引为前提**：`feed` / `dream_apply` / `approve` 只在索引已存在时增量同步（`index_sync.status=skipped` 表示索引尚未建立，不会自动全量建库，仍需手动 `POST /index/rebuild` 或 MCP `rebuild_index`）；增量失败写入不回滚，索引标记为 dirty（`<index>.dirty`）并在下次检索前自动重试，若自动刷新仍失败会明确报错并保留标记。
- **语义画像已预计算进索引**：条目语义画像（主题词 / 具名键 / 正负从句）随增量建索引落库 `semantic_profiles` 表，查询直接读库比对，不再扫描条目正文；私有库（53 条 / 927 chunk）p50 由 50.24 / 63.79 / 65.23 ms 降到 18.27 / 24.21 / 23.67 ms（keyword / hybrid / vector），公开样本库 4.56 / 9.79 / 9.52 ms。旧索引缺画像时查询降级现算、不报错，下次增量重建自动补建画像（不重算向量）。
- **语义冲突宁漏勿错杀**：只认同主题（主题词重合 ≥4）+ 同具名键 + 正负对立 + 对立从句提及对方标题主题词，归档/会话/快照/画像/索引/变更日志不作冲突源；同类型多值、同向表述、擦边提及不标（合成负例 0 误报，私有 53 条检出 2 对均为期望冲突对）。
- **私有集无依据拒答不硬调**：keyword / vector 私有拒答率仍 0.75（各 1 题漏拒）；为拦住它会拖掉公开集指标，覆盖率阈值 0.65 与 vector 距离 0.558 维持不动；hybrid 阈值 0.054 → 0.048 只用于救回私有 2 道被误拒的支持题（公开拒答率 1.0 不变）。

## 与 agent-memory-kit 的关系

[agent-memory-kit](https://github.com/muotisi661/agent-memory-kit) 是记忆治理的「库」（规则 + `amk.py` 工具），
MemLayers 是它之上的「应用」：把同一套治理理念做成可交互、可演示的完整系统。两个仓库互相导流。

## License

MIT
