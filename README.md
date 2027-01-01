# MemLayers

**带分层记忆治理的个人 AI Agent 系统，本地模型驱动，开源。**

A personal AI agent system with layered memory governance — local-model driven, open source.

当前版本 **v0.4.0** · 309 项测试全绿 · MIT。

[项目主页](https://muotisi661.github.io/MemLayers/) · [Releases](https://github.com/muotisi661/MemLayers/releases) · [更新日志](CHANGELOG.md)

大多数 AI 助手的「记忆」只是一段不断变长的聊天记录。MemLayers 把记忆当成需要治理的资产：
分层存放、带保鲜期、过期要重新验证、冲突时改写原句而不是叠补丁。

## 四层记忆

| 层 | 角色 | 特点 |
|---|---|---|
| L0 KERNEL | 每次启动必读的核心事实 | 有字符上限，逼着取舍 |
| L1 VAULT | 结构化长期记忆 | 按主题分目录，带 frontmatter |
| L2 INDEX | 索引与摘要 | 快速定位，不存全文 |
| L3 ARCHIVE | 归档 | 过期/被替代的条目沉底，不删除 |

每条记忆带 `verified` 日期，保鲜状态用时现算、不落盘存状态；易腐值只记查法不记值。

## 路线图

- **第一期 · 记忆层可视化**（已完成）：四层流转、保鲜衰减时间轴、dream 归并 diff、投喂判定交互 —— M4 可视化前端已收口（静态托管 + 四层玻璃板 + 时间轴筛选 + 投喂闭环 + dream 演示）
- **第二期 · 本地 RAG 问答**（已完成）：切分索引 + 混合检索（RRF k=30）+ 保鲜降权 + 冲突标注 + 覆盖率拒答 + `/ask` 问答与前端问答区 + 自建评估集（hybrid Recall@5 0.94 / 冲突 1.0 / 拒答 1.0）
- **第三期 · 内容摄入流水线**：视频转录/网页文章自动提炼入库，去重与冲突检测

## 与 agent-memory-kit 的关系

[agent-memory-kit](https://github.com/muotisi661/agent-memory-kit) 是记忆治理的「库」（规则 + `amk.py` 工具），
MemLayers 是它之上的「应用」：把同一套治理理念做成可交互、可演示的完整系统。两个仓库互相导流。

## 快速启动

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows；Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# 或 uv pip install -e .（依赖已锁版本在 pyproject.toml）
# M6 检索层依赖：fastembed==0.10.1（BAAI/bge-small-zh-v1.5，首次运行下载 ONNX 模型，无 PyTorch）
# 与 sqlite-vec==0.1.9（pre-v1，锁版本；换 embedding 模型必须重建索引）
# 一条命令启动（默认 127.0.0.1:8000，可用 MEMLAYERS_HOST / MEMLAYERS_PORT 覆盖）
python -m backend.app
# 等价写法：uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

启动后打开 `http://127.0.0.1:8000` 即见可视化前端（单页、无构建、无外部 CDN，离线可开）；`http://127.0.0.1:8000/docs` 看 OpenAPI；`GET /health` 是连通性探针。

## 页面功能一览

打开 `http://127.0.0.1:8000` 后，从上到下依次是：

- **顶部状态行**：沙盒模式提示（所有写入只落 `.sandbox/vault`，样本原件不改）。
- **hero 记忆总量**：条数 / 字符数，由 `GET /layers` 现算。
- **四层玻璃板**：L0/L1/L2/L3 各层的职责、条目数、字符量与 L0 双配额条（KERNEL 2200 / user 1375）；点击玻璃板可按层筛选下方条目表（再点取消）。
- **保鲜时间轴**：拖动日期滑杆（-30 ~ +180 天）调 `GET /freshness?at=`，条目档位（新鲜/临期/过期/缺 verified）与四档计数随基准日现算。
- **记忆条目与详情**：表格展示标题/路径/标签/verified/保鲜，点击行展开正文与 warnings。
- **投喂判定**：输入一句话或点四类示例（易腐/约束/流程/判不了）→「判定」调 `POST /feed` 只给结论不落盘 →「写入沙盒」才落盘 →「重置沙盒」调 `POST /sandbox/reset` 恢复初始。
- **摄入待审**：投喂判定下方的「摄入待审」面板，`GET /ingest` 列出 `pending` 卡片（候选要点、来源、mode 徽标、建议层级、预检相似/冲突标注、阶段耗时），「确认入库」调 `POST /ingest/{id}/approve` 落沙盒、「丢弃」调 `POST /ingest/{id}/discard` 只改状态；失败任务保留错误码与降级提示。
- **dream 归并**：点「预览归并」调 `POST /dream/preview` 显示 diff（旧句红删线、新句绿、受影响文件与 verified 更新说明；无冲突时显示明确空状态）→「应用到沙盒」调 `POST /dream/apply` 只写沙盒并刷新四层板/条目表/保鲜计数 → 再次预览应显示无冲突 → 重置沙盒后冲突对恢复。
- **记忆问答**：输入问题（或点冲突/流程/无依据三题示例）→「提问」调 `POST /ask`，展示回答、`mode` 徽标（`llm` 生成 / `extractive` 摘录式降级）、引用出处列表（编号 + 标题链 + 路径 + layer + 保鲜档位 + verified 徽标，点路径可展开条目详情）、冲突提示（冲突组、preferred 与取代关系）、`low_confidence` 时的「不知道」态与降级原因；「重建索引」按钮调 `POST /index/rebuild` 现建索引（首次没索引时 `/ask` 会返回 400 提示先建索引）。
- **移动端与无障碍**：390px 宽单列不溢出；键盘焦点可见；尊重 `prefers-reduced-motion`。

## 页面截图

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

### 移动端

![移动端 390px 宽单列布局](docs/assets/mobile.png)

390px 视口下单列排布不溢出。

### 记忆问答

![记忆问答：mode 徽标、冲突提示与引用出处列表](docs/assets/ask.png)

问「本地端口到底是 11434 还是 8080？」→ 顶部徽标标明 `mode: extractive 摘录式` 与降级原因 → 冲突提示给出 preferred（verified 较新）与被取代条目 → 引用出处列表带路径、标题链、layer、保鲜与 verified 徽标（此图未配置 LLM，走摘录式降级；配置 `MEMLAYERS_LLM_*` 后同一位置显示 `mode: llm 生成`）。

### 记忆问答移动端

![记忆问答 390px 单列不溢出](docs/assets/ask-mobile.png)

390px 视口下问答区单列排布、长路径与冲突组徽标换行不溢出。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MEMLAYERS_VAULT` | `sample-vault/` | 源 vault（只读原件，任何写接口都不碰） |
| `MEMLAYERS_SANDBOX_DIR` | `.sandbox/vault/` | 沙盒副本目录（已 `.gitignore`） |
| `MEMLAYERS_HOST` / `MEMLAYERS_PORT` | `127.0.0.1` / `8000` | 监听地址 |
| `MEMLAYERS_TOKEN` | 未设（不鉴权） | 可选访问令牌；设定后 API 要求 `Authorization: Bearer <token>`，静态页与 `/health` 豁免 |
| `MEMLAYERS_INDEX_PATH` | `.sandbox/index.sqlite` | M6 检索索引单文件 SQLite（落沙盒目录，已 `.gitignore`） |
| `MEMLAYERS_INGEST_DIR` | `.sandbox/ingest/` | M13 摄入任务与候选 JSON 目录（沙盒同级，不进源 vault，已 `.gitignore`） |
| `MEMLAYERS_INGEST_TIMEOUT` | `10` | M13 网页抓取超时秒数（`url` 摄入） |
| `MEMLAYERS_INGEST_INBOX` | `.sandbox/ingest/inbox/` | M14 本地媒体投喂目录（`media_file` 只收此目录内纯文件名） |
| `MEMLAYERS_ASR_MODEL` | `large-v3` | M14 ASR 模型档位（可填本地模型目录路径）；默认从官方 HF `Systran/faster-whisper-large-v3` 锁 revision 拉取 |
| `MEMLAYERS_ASR_REVISION` | 按档位锁 commit | 覆盖模型 revision（默认 `large-v3` 锁 `edaa852ec7e145841d8ffdb056a99866b5f0a478`） |
| `MEMLAYERS_ASR_DEVICE` / `MEMLAYERS_ASR_COMPUTE_TYPE` | `cpu` / `int8` | M14 推理设备与量化（6GB 显存放不下 large-v3 时的默认档；可设 `cuda` + `int8_float16`） |
| `MEMLAYERS_ASR_LANGUAGE` | `auto` | M14 转写语言（`auto` 自动检测，或 `zh` 等） |
| `MEMLAYERS_ASR_CPU_THREADS` | `0`（自动） | M14 CPU 线程数 |
| `MEMLAYERS_ASR_DOWNLOAD_ROOT` | 未设 | M14 模型下载根目录（HF 缓存目录） |
| `MEMLAYERS_FFMPEG` | PATH 里的 `ffmpeg` | M14 抽音频用的 ffmpeg 可执行文件路径 |
| `MEMLAYERS_LLM_BASE_URL` | 未设（摘录式降级） | M8 问答 LLM 地址（OpenAI 兼容，如 `http://127.0.0.1:8080/v1`）；与 MODEL 同时设置才启用 |
| `MEMLAYERS_LLM_MODEL` | 未设（摘录式降级） | M8 问答 LLM 模型名 |
| `MEMLAYERS_LLM_API_KEY` | 未设（不发鉴权头） | 可选；设置后以 `Authorization: Bearer *** 调用 LLM |
| `MEMLAYERS_LLM_TIMEOUT` | `60` | 可选；LLM 请求超时秒数 |
| `MEMLAYERS_LOCK_TIMEOUT` | `10` | 跨进程写锁等待超时秒数（超时返回明确错误，不死等） |
| `MEMLAYERS_LOCK_FILE` | `.sandbox/.memlayers-write.lock` | 跨进程写锁文件（默认沙盒目录同级，reset 不误删） |

### 沙盒与读写口径

- 启动时把源 vault 复制到沙盒目录；**所有只读接口（`/layers`、`/memories`、`/memories/{id}`、`/freshness`）统一读沙盒**，写接口只写沙盒，样本源 `sample-vault/` 永不被改写。
- `POST /sandbox/reset` 一键清空沙盒并从源重新复制，reset 后沙盒即样本原件；`GET /sandbox` 看沙盒状态。
- `POST /ingest` 摄入是 feed 的上游：建任务时同步完成抓取/提炼/预检并存 `pending`，**默认不落盘记忆库**；只有 `POST /ingest/{id}/approve` 才走 `run_feed(apply=True)` 落沙盒（持写锁），`POST /ingest/{id}/discard` 只改状态。任务与候选存 `.sandbox/ingest/`（沙盒同级目录，不进 `sample-vault`）。
- **跨进程写锁**：所有写路径（REST `/feed`、`/dream/*`、`/ingest/{id}/approve|discard`，MCP 写工具，CLI `approve|discard`）共用 `backend/write_lock.py` 的进程内 `RLock` + 沙盒目录文件锁（`.sandbox/.memlayers-write.lock`，Windows `msvcrt.locking` / POSIX `fcntl.flock`）；等待超过 `MEMLAYERS_LOCK_TIMEOUT`（默认 10 秒）抛明确中文错误（REST 503、MCP ToolError、CLI 退出码 1），不会无限阻塞。
- `POST /feed` 投喂判定（规则引擎 v1）：返回判定层级 + 理由 + 目标路径建议；`apply=true` 才写入沙盒。规则顺序：易腐值 → 约束/偏好（L0 候选，满时只给挤掉建议不自动挤）→ 流程/步骤 → 长文/资料 → 一句话事实 → 判不了进 inbox。
- `POST /dream/preview` 归并预览：输入两条冲突条目 id（`{"ids": ["kernel/KERNEL.md", "memory/facts/local-model-port.md"]}`），省略 `ids` 则自动检测样本库冲突对；返回旧句→新句改写 diff、受影响文件与 `fingerprint`，**不落盘**。改写口径是改写原句不留补丁（旧值整句更新，去掉「旧记录/待归并」类括号注释），并把目标条目的 `verified` 更新为两者较新日期。冲突判定覆盖同主题同类型「单值对单值」的可判定值：端口、版本号（`版本 v1.2.0` / `1.2.0`）、日期（`截止日期：2027-01-31` / `2027年2月1日`）、价格/金额（`¥199/月` / `2500 元/年`）、IP/主机名（IPv4 字面量、`主机 api.example.com`）；主题词重合 ≥2 且归一化后值不同才判冲突，同义写法（`¥199/月` = `199 元/月`）不误报，正文裸日期/小数/容量数字/同类型多值不收（宁漏勿错杀）。`conflicts[].kind` / `rewrites[].kind` 为 `port`/`version`/`date`/`price`/`host`。
- `POST /dream/apply` 应用归并：把预览改写写入沙盒副本，返回回执（`changed_files`、改后片段 `after_snippet`）；`POST /sandbox/reset` 一键恢复样本原件。**apply 前冲突重检**：请求体可带 `expected`（预览返回的 `fingerprint`），apply 在写锁内重新跑冲突检测后比对指纹，预览后状态已变（冲突消失/新增、目标文件被改）返回 `409` 拒绝并说明当前冲突状态，不改写任何文件；须重新预览后再应用。省略 `expected` 时按当前最新方案应用（兼容旧调用）。

### dream 归并 curl 实测

```bash
# 1）预览（自动检测端口冲突对）：只看 diff，不改文件
curl -X POST http://127.0.0.1:8000/dream/preview -H "Content-Type: application/json" -d "{}"
# 也可显式指定两条条目：
curl -X POST http://127.0.0.1:8000/dream/preview -H "Content-Type: application/json" \
  -d "{\"ids\": [\"kernel/KERNEL.md\", \"memory/facts/local-model-port.md\"]}"

# 2）应用（只写沙盒）
curl -X POST http://127.0.0.1:8000/dream/apply -H "Content-Type: application/json" -d "{}"
# 复核：KERNEL 不再含 11434，已改为 8080
curl http://127.0.0.1:8000/memories/kernel/KERNEL.md

# 3）重置沙盒，恢复样本原件
curl -X POST http://127.0.0.1:8000/sandbox/reset
```

### 接口一览

| 接口 | 用途 |
|---|---|
| `GET /health` | 连通性探针 |
| `GET /layers` | 四层概览（L0 含 KERNEL/user 子项配额与合计占用率） |
| `GET /memories?layer=L1` | 条目列表（id/title/tags/verified/freshness） |
| `GET /memories/{id}` | 条目详情（含 content/path/warnings） |
| `GET /freshness?at=YYYY-MM-DD` | 时间轴保鲜现算 |
| `POST /ingest` | M13+M14 摄入建任务（`url`/`text`/`media_file` 三选一；音视频 URL 走下载→抽音频→ASR 转录→提炼→预检，默认不落盘） |
| `GET /ingest?status=pending` | 待审任务列表（摘要：模式、相似/冲突计数、落盘路径、媒体 ASR 档位/耗时；`status` 可选 `pending`/`approved`/`discarded`/`failed`） |
| `GET /ingest/{id}` | 任务详情（候选 `draft` + 预检 `precheck` + 审批/丢弃回执） |
| `POST /ingest/{id}/approve` | 审核通过：写锁内走 `run_feed` 落沙盒，返回回执 |
| `POST /ingest/{id}/discard` | 丢弃待审任务（不写记忆库） |
| `POST /feed` | 投喂判定（规则引擎 v1，可选写入沙盒） |
| `POST /dream/preview` | 归并预览（冲突改写 diff，不落盘） |
| `POST /dream/apply` | 应用归并到沙盒副本（返回回执） |
| `GET /sandbox` | 沙盒状态 |
| `POST /sandbox/reset` | 清空沙盒并从源重新复制 |
| `POST /index/rebuild` | M6 检索索引增量重建（按文件 hash 只重算变更篇；返回 chunk 数、耗时、模型名、维度、跳过数） |
| `GET /search?q=&k=&mode=` | M6 三模式检索（`hybrid`/`vector`/`keyword`；RRF k=30、stale 0.85、冲突标注、`low_confidence`） |
| `POST /ask` | M8 问答后端（内部走 hybrid 检索；返回 `answer`/`citations`/`conflict`/`low_confidence`/`mode`；LLM 未配置或失败时摘录式降级） |

### M6 混合检索 curl 实测

```bash
# 1）重建沙盒索引（首次全量；之后同一 vault 再调只重算变更篇）
curl -X POST http://127.0.0.1:8000/index/rebuild

# 2）三模式检索（k 默认 5，mode 默认 hybrid）
curl "http://127.0.0.1:8000/search?q=端口&k=5&mode=hybrid"
curl "http://127.0.0.1:8000/search?q=端口&k=5&mode=vector"
curl "http://127.0.0.1:8000/search?q=端口&k=5&mode=keyword"
```

检索口径：RRF 融合 `k=30`；保鲜降权系数 fresh `1.0` / aging `0.9` / stale `0.85` / missing `1.0` 并标注缺 verified；冲突对分单值型（端口/版本/日期/价格/主机）与语义型（同主题同键正负对立，`conflict_kind=semantic`），命中冲突一方而另一方不在 top-k 时以 `conflict_supplement=true` 补入结果末尾（`score=0`、不占 top-k 名额、不计 Recall@5），双方都标 `conflict_group` 与 `preferred`（verified 较新者；verified 相同以宣告停用/改动一方为准）。`low_confidence` 有两道判定（OR，任一触发即拒答）：① top-1 分数/距离阈值（hybrid top-1 < `0.048`、keyword top-1 < `0.027`、vector top-1 距离 > `0.558`，2027-01-01 公开集 + 私有集分布复核）；② 查询覆盖率（内容字符覆盖率在返回 top-k 正文与全库正文均 < `0.65`，拦「实体命中但所问属性不在库内」的无依据题）。响应回显 `query_coverage` / `library_coverage` / `uncovered_chars` 与 `low_confidence_thresholds`，依据见 `docs/eval-log.md`。索引文件默认 `.sandbox/index.sqlite`（已 `.gitignore`），换模型须重建。

## M8 问答后端 curl 实测

```bash
# 1）先建索引（同 M6），再提问；未配置 LLM 时自动摘录式降级（mode=extractive）
curl -X POST http://127.0.0.1:8000/index/rebuild
curl -X POST http://127.0.0.1:8000/ask -H "Content-Type: application/json" \
  -d "{\"q\": \"本地端口到底是 11434 还是 8080？\", \"k\": 5}"

# 2）接入 OpenAI 兼容本地模型（示例占位符，按需替换；不要提交真实密钥）
export MEMLAYERS_LLM_BASE_URL="http://127.0.0.1:8080/v1"
export MEMLAYERS_LLM_MODEL="<model-name>"
export MEMLAYERS_LLM_API_KEY="<optional-api-key>"
python -m backend.app
```

`POST /ask` 口径：

- 请求 `{"q": "问题", "k": 5}`（`k` 1-20，默认 5）；内部固定走 hybrid 检索（不改检索参数与评估集）。
- 响应：`answer`（回答文本）、`citations[]`（编号 `n` 与回答里的 `[n]` 对应，含 `path`/`title_chain`/`layer`/`verified`/`freshness`/`stale`/`snippet`/冲突字段）、`conflict`（`detected`/`groups`/`message`，命中冲突对时指出并以 `preferred` 即 verified 较新者为准）、`low_confidence`、`mode`（`llm` 生成 / `extractive` 摘录降级），另有 `refused`/`degraded`/`degrade_reason`/`degrade_detail`。
- LLM 配置走环境变量 `MEMLAYERS_LLM_BASE_URL` / `MEMLAYERS_LLM_MODEL` / `MEMLAYERS_LLM_API_KEY`（可选）/ `MEMLAYERS_LLM_TIMEOUT`（可选，默认 60s），OpenAI 兼容 `/v1/chat/completions`。未配置或调用失败（超时/非 200/空回答）时摘录式降级（top-k 片段 + 出处，不生成），接口不报错、不回显密钥。
- 回答口径：只依据检索片段并带引用；冲突必须指出并以 preferred 为准；`low_confidence` 时确定性拒答「不知道」并展示最接近出处（不调用 LLM，不自由发挥补齐）；`stale` 来源在回答与引用里标注可能过期。
- 鉴权与沙盒沿用：`/ask` 纳入可选 Bearer token 保护；索引仍在沙盒目录，不动 `sample-vault/` 原件。

### 前端问答区

页面最下方「记忆问答」玻璃面板（沿用同一套液态玻璃样式与 CSS token，无构建、无外链 CDN）：

- 输入问题或点三题示例（冲突 / 流程 / 无依据），点「提问」或回车 → `POST /ask`（`{"q": ..., "k": 5}`）；
- 结果区顶部徽标标明 `mode: llm 生成` 或 `mode: extractive 摘录式`，并显示降级原因（如 `no_llm_config` / `llm_error`）与 `low_confidence` 徽标；
- 回答正文下方是「引用出处（N）」列表：编号、标题链、可点的路径（点开即在详情面板查看该条目）、`layer` 徽标、保鲜档位点（新鲜/临期/过期/缺 verified）、`verified`、以及 `stale` 的「可能过期」标记与冲突的 preferred / 被取代标记；
- 命中冲突对时单独给出「冲突提示」块：冲突组、preferred（verified 较新）与它取代的条目；
- `low_confidence` 时给出明确的红色「不知道」态说明（含原因 `low_confidence_reason`），回答与出处仅供人工判断；
- 「重建索引」按钮调 `POST /index/rebuild` 并回报 chunk 数 / 重算与跳过篇数 / 模型与维度；
- 设了 `MEMLAYERS_TOKEN` 时沿用页面已有的 401 令牌弹窗逻辑（`localStorage` 存 `memlayers_token`，请求统一走 `authFetch` 带 `Authorization` 头）。

### 第二期评估结果（评估集 v1.1，32 题，基准日 2027-01-01）

命令：`python eval/run_eval.py --date 2027-01-01 --calibrate --json eval/results/m8-semantic-conflict.json`（配置快照：评估集 v1.1 32 题 = 事实 12 / 跨篇 8 / 冲突 7 / 无依据 5，含 2 道语义冲突合成题；RRF k=30 / stale 0.85 / coverage_min 0.65 / hybrid 分数阈值 0.048 / bge-small-zh-v1.5 512 维 / 14 文件 15 chunk）。详细数据见 `docs/eval-log.md`。

| 模式 | Recall@5 | 引用正确率 | 冲突处理正确率 | 无依据拒答率 | p50 延迟(ms) |
|---|---|---|---|---|---|
| hybrid | **0.9444** | 0.9259 | **1.0** | **1.0** | 10.03 |
| keyword | 0.9259 | 0.8889 | 1.0 | 1.0 | 3.64 |
| vector | 0.9444 | 0.9259 | 1.0 | 1.0 | 9.5 |

27 道支持题 0 误拒；未全命中题号为排序问题（hybrid/vector F12、X19；keyword F12、X13、X19），不在问答层范围。旧 30 题子集同口径复跑无回退（keyword 0.92 / hybrid 0.94 / vector 0.94）。

另有一次私有真实笔记库上的 20 题小样本评估（样本池 50 篇，题目与路径不进仓），三模式聚合数字与口径见 `docs/eval-log.md`「真实库私有集」一节。

## M13 摄入后端 curl 实测

```bash
# 1）文本摄入（未配 LLM 时摘录式降级 mode=extractive；默认 pending 不落盘）
curl -X POST http://127.0.0.1:8000/ingest -H "Content-Type: application/json" \
  -d "{\"text\": \"本地模型服务端口改为 9999，客户端需要同步更新连接地址。\"}"

# 2）网页摄入（标准库抓取抽正文；非 HTML/音视频等返回明确错误与降级建议）
curl -X POST http://127.0.0.1:8000/ingest -H "Content-Type: application/json" \
  -d "{\"url\": \"https://example.com/article\", \"title\": \"可选标题\"}"

# 3）看待审列表与任务详情（含 similar 路径+分数、conflict 候选）
curl "http://127.0.0.1:8000/ingest?status=pending"
curl http://127.0.0.1:8000/ingest/<task-id>

# 4）审核通过落盘沙盒（或丢弃）
curl -X POST http://127.0.0.1:8000/ingest/<task-id>/approve
curl -X POST http://127.0.0.1:8000/ingest/<task-id>/discard
```

摄入口径：

- 任务字段：`id`/`status`（`pending`/`approved`/`discarded`）/`execution`（当前 `sync`，预留 `async`）/`source`/`draft`/`precheck`/`approval`/`discard`；任务 JSON 存 `.sandbox/ingest/`，不进 `sample-vault/`。
- 提炼：LLM 走现有 `MEMLAYERS_LLM_*`（OpenAI 兼容），产出候选 `title`/`points`/`source`/`suggested_layer`/`content`；未配置、调用失败或返回非法 JSON 时降级摘录式（标题 + 首段 + 来源链接），`mode` 标明 `llm` 或 `extractive`，错误详情不回显密钥。`suggested_layer` 只是建议，approve 仍按 `/feed` 规则引擎判定落点。
- 预检：候选与现有库 hybrid 检索比对（索引自动增量刷新），`similar` 给已有相似条目路径 + 分数（阈值沿用 `low_confidence` 的 hybrid 分数阈值 0.054），`conflicts` 标同主题不同值候选（端口/版本/日期/价格/主机，复用 dream 自动口径，`topic` 为值类型）；**只标注不拦截**，索引/模型不可用时预检降级说明原因，不阻断建任务。
- 抓取：仅 `http/https` 网页，2MB / 2 万字符上限；失败（非法协议、HTTP 错误、网络、体积、非 HTML/音视频/二进制、抽不到正文）返回明确中文错误与降级建议——音视频指向 M14，其他给 `text` 模式降级提示，不静默。
- 安全：`/ingest*` 纳入可选 Bearer 鉴权；approve 与 discard 持全局写锁（与 `/feed`、`/dream/apply` 同一把）；未落盘（如 L0 满）返回 `409` 且任务保持 `pending`。

## M14 音视频段（yt-dlp 下载 + 本地 ASR 转录 + 降级三档）

可选依赖（不进核心依赖，未装时音视频链路明确报缺依赖，文本/网页摄入照常）：

```bash
pip install -e ".[media]"          # 等价于 pip install -r requirements-media.txt
# 另需系统 PATH 里有 ffmpeg（或用 MEMLAYERS_FFMPEG 指路径）
# 依赖锁版本：yt-dlp==2026.12.12、faster-whisper==1.2.1、av==16.1.0
```

- **下载段**：yt-dlp 锁 `2026.12.12`（`pyproject.toml` 的 `[project.optional-dependencies].media` + `requirements-media.txt`）；只走默认参数，**不带 cookie、不自动登录、不做反爬对抗**。
- **抽音频**：ffmpeg 转 16kHz 单声道 PCM WAV。
- **ASR**：faster-whisper `1.2.1` 本地推理（`av` 锁 `16.1.0`：faster-whisper 1.2.1 调 `av.open(metadata_errors=...)`，PyAV 19 已移除该参数，不锁会直接 `TypeError`）。默认档 `large-v3`（官方 HF `Systran/faster-whisper-large-v3`，锁 revision `edaa852ec7e145841d8ffdb056a99866b5f0a478`），设备默认 `cpu` + `int8`（6GB 显存放不下 large-v3；`MEMLAYERS_ASR_DEVICE=cuda` + `MEMLAYERS_ASR_COMPUTE_TYPE=int8_float16` 可覆盖，实际档位如实写进任务）。转录带时间戳：`transcript.txt` 每行 `[mm:ss.s -> mm:ss.s] 文本`，`transcript.json` 保留全量 segments。
- **流程接入**：`POST /ingest {"url": "..."}` 命中音视频（URL 后缀 `.mp4/.m4a/.mp3/…` 或视频站点 douyin/youtube/bilibili/…），或网页响应 `audio/*`/`video/*` 时自动走媒体链路；转录文本进入现有提炼（LLM / 摘录式降级）→ 预检（similar/conflict 只标注）→ 待审 `pending`，**默认不落盘**，`approve` 才写沙盒。
- **状态与耗时（不假装实时）**：`execution` 仍为 `sync`（同步长耗时如实标注，第一版不做真 async）；`stages[]` 逐阶段记录 `name/status/duration_ms/detail`（`download`/`audio_extract`/`transcribe`/`refine`/`precheck`，本地文件投喂的 `download` 为 `skipped`），任务顶层 `duration_ms` 为总耗时；`media.asr` 记录实际档位与速度（`model`/`model_revision`/`device`/`compute_type`/`language`/`segment_count`/`chars`/`transcribe_s`/`audio_duration_s`/`speed_x_realtime`）。
- **降级三档**：
  1. 自动抓取失败（反爬/登录态/链接失效/不支持）→ `422`/`502`，`detail` 为对象：`message`（中文原因）、`task_id`、`stage`、`code`（`cookies_required`/`unsupported_url`/`not_found`/`blocked`/`timeout`/`missing_dependency`…）、`hint`（提示改用 `text` 模式粘贴转录文本，或把文件放进 `.sandbox/ingest/inbox/` 用 `media_file` 投喂）、`stages`；
  2. 手动投喂：`POST /ingest {"text": "..."}`（M13 已就绪），或 `POST /ingest {"media_file": "文件名"}`（只收 inbox 内纯文件名 + 音视频后缀，拒绝路径穿越，跳过下载直接抽音频转写）；
  3. 失败留档：媒体链路失败落一条 `status=failed` 任务（`error.stage/code/message/hint` + 已执行阶段耗时），`GET /ingest?status=failed` 可查，**不静默丢弃**；`approve`/`discard` 对 failed 返回 `409`。
- **沙盒与安全**：媒体文件、16k wav、`transcript.txt/json` 只落 `.sandbox/ingest/media/<task_id>/`（`MEMLAYERS_INGEST_DIR` 覆盖后仍在该 ingest 目录内），不进源 vault；`/ingest*` 纳入可选 Bearer 鉴权不变（`MEMLAYERS_TOKEN`）；错误详情脱敏（URL 查询串/签名、密钥不回显）。

实测（2027-01-01，Windows + RTX 4050 Laptop 6GB + 16 线程 CPU；验收素材为维护者提供的抖音技术视频，时长 235.0s、音频 1,439,618 字节）：

- 链接直投 yt-dlp：抖音要求新鲜 Cookie（`Fresh cookies (not necessarily logged in) are needed`）→ `422` + `cookies_required` + failed 任务（`download failed 1563ms`），不做反爬对抗，`hint` 指向 `text`/`media_file`；
- 素材音频走全链（真实 yt-dlp 下载 0.9s → ffmpeg 抽音频 0.3s → faster-whisper `large-v3` CPU `int8` 转写 227.7s / 235.0s ≈ **1.03× 实时**，137 段、1363 字、语言置信度 0.9986 → refine 13.7s（本地 LLM 返回非 JSON，按既有口径摘录式降级）→ 预检 0.5s，4 相似 / 2 冲突只标注不拦截）：任务 `pending` 只进待审，未落盘。
- 模型权重来源官方 HF `Systran/faster-whisper-large-v3` 锁定 revision；本机因 HF Hub 客户端断流改为按同 revision 用 curl 预取到本地模型目录，用 `MEMLAYERS_ASR_MODEL=<本地目录>` 指过去（默认未设该变量时从 HF 拉同 revision）。

## M15 摄入待审：前端待审区 + CLI + MCP ingest 工具

摄入仍是「先审后入」：建任务 → `pending` 待审 → 人工 `approve` 才落沙盒（`discard` 只改状态）。M15 给这条流水线补上三处入口，口径与 REST 完全一致。

### 前端待审区

页面「投喂判定」下方新增「摄入待审」玻璃面板（沿用同一套液态玻璃 token，无构建、无外链）：

- 待审卡片：标题、候选要点（`draft.points`）、来源（`source`）、mode 徽标（`llm` 绿 / `extractive` 摘录式并带 `degrade_reason` 降级原因）、建议层级、相似与冲突标注（预检 `similar` 路径+分数、`conflicts` 说明，只标注不拦截）、阶段耗时（`stages[]` 每阶段名/状态/耗时）；
- 「确认入库」→ `POST /ingest/{id}/approve`（后端写锁内走 `run_feed(apply=True)` 落沙盒，approve 后刷新四层板/条目表/保鲜计数）；「丢弃」→ `POST /ingest/{id}/discard`（只改状态）；均走现有 `authFetch`，设了 `MEMLAYERS_TOKEN` 时沿用 401 令牌弹窗；
- 空态明确提示（暂无待审任务）；`failed` 任务不隐藏，单独红色卡片展示错误码、失败阶段、原因与降级提示（`error.code`/`stage`/`message`/`hint`）及已耗阶段；
- 390px 窄屏单列、卡片头部纵向排布、按钮平分、长 URL/路径断行不溢出（`overflow-wrap: anywhere`）。

### CLI（`python -m backend.ingest_cli`）

直连后端逻辑、不经 HTTP（approve 复用 `app.approve_ingest`、discard 复用 `app.discard_ingest`、建任务复用 `app.post_ingest`），口径与 REST `/ingest*` 一致；中文简洁输出，退出码 0 成功 / 1 失败：

```bash
python -m backend.ingest_cli list                      # 待审列表（默认 pending）
python -m backend.ingest_cli list --status failed      # 其他状态：approved/discarded/failed/all
python -m backend.ingest_cli show <task_id>            # 详情：要点/来源/预检相似冲突/阶段耗时/失败原因/回执
python -m backend.ingest_cli approve <task_id>         # 确认入库（落沙盒副本）
python -m backend.ingest_cli discard <task_id>         # 丢弃（只改状态）
python -m backend.ingest_cli add "<url 或 文本>" [--title 标题]   # http(s):// 开头按 url 投喂，其余按 text
```

| 子命令 | 说明 |
|---|---|
| `list [--status]` | 待审任务列表（`mode`、建议层级、相似/冲突计数、耗时） |
| `show <id>` | 候选要点、来源、预检相似/冲突明细、阶段耗时、failed 错误码+降级提示、approve/discard 回执 |
| `approve <id>` | 同 `POST /ingest/{id}/approve`：写锁内 `run_feed(apply=True)` 落沙盒 |
| `discard <id>` | 同 `POST /ingest/{id}/discard`：只改状态 |
| `add <url\|text>` | 同 `POST /ingest`：`http(s)://` 开头按 `url`，其余按 `text` |

错误文案与 REST 同口径（404 任务不存在 / 400 id 非法 / 409 仅 pending 可操作 / 抓取失败带错误码与降级建议）。

### MCP ingest 工具（仅 `MEMLAYERS_MCP_WRITE=1` 注册）

- `ingest_url(url)`：薄封装 `POST /ingest`，只建 `pending` 待审任务，**不写入记忆库**；
- `list_pending()`：薄封装 `GET /ingest?status=pending`，看待审摘要；
- **不暴露 approve/discard**：批准留给人（网页面板 / REST / CLI），工具描述与 server instructions 写明；开关关仍只有五件只读工具，开关开为十件（只读五件 + 写工具五件）。

### 批准口径（三处一致）

1. 建任务（REST `POST /ingest` / CLI `add` / MCP `ingest_url`）→ `status=pending`，只写 `.sandbox/ingest/`，默认不落盘记忆库；
2. 人工审核（前端待审卡片 / CLI `show` / MCP `list_pending` 看待审）；
3. 人工批准（前端「确认入库」/ CLI `approve` / REST `POST /ingest/{id}/approve`）才在写锁内走 `run_feed(apply=True)` 写沙盒副本；`discard` 只改状态；`failed` 任务 409 拒绝 approve/discard，保留错误码与降级提示可查。

## MCP 接入（stdio；默认只读，写工具默认关闭）

MemLayers 提供 MCP server（官方 Python SDK `mcp==2.4.1`，stdio 传输），让 Claude Code、Cursor 等 MCP 客户端直接操作分层记忆库。**默认只读**：未设开关时注册五件只读工具与三类只读资源（`memlayers://layers` / `memlayers://freshness` / `memlayers://memory/{id}`，见下文「资源一览」），写工具（M12 的 `feed_memory` / `dream_preview` / `dream_apply`，M15 的 `ingest_url` / `list_pending`）需显式设置 `MEMLAYERS_MCP_WRITE=1` 才注册（见下文「写工具（默认关闭）」）；写开关不影响资源注册。

启动命令（客户端拉起时用同一条命令，不需要先启动 HTTP 服务）：

```bash
python -m backend.mcp_server
```

配置沿用现有环境变量，不新增配置文件：`MEMLAYERS_VAULT`（默认 `sample-vault/`）、`MEMLAYERS_SANDBOX_DIR`、`MEMLAYERS_INDEX_PATH`、`MEMLAYERS_LLM_*`（见上文「环境变量」）。默认读写都落沙盒副本，源 vault 只读；索引（默认 `.sandbox/index.sqlite`）需先用 `python -m backend.app` 启动后调一次 `POST /index/rebuild` 生成，否则检索与问答返回索引未建立的明确错误。

### 工具一览

| 工具 | 参数 | 返回语义 |
|---|---|---|
| `search_memories` | `query`（str，必填）；`k`（int，默认 5）；`mode`（`hybrid`/`vector`/`keyword`，默认 `hybrid`） | 检索分层记忆库，返回 chunk 列表：`path`/`title_chain`/`snippet`/`layer`/`verified`/`freshness`，冲突标注 `conflict_group`/`preferred`/`conflict_with`，以及 `low_confidence`。字段与 `GET /search` 一致 |
| `ask_memory` | `question`（str，必填）；`k`（int，默认 5） | 带引用的问答：`answer`/`citations`/`conflict`/`low_confidence`/`mode`/`degraded`。字段与 `POST /ask` 一致 |
| `list_layers` | 无 | 四层概览：每层条目数与字符占用，L0 拆 `KERNEL.md` / `user.md` 子项配额与占用率。与 `GET /layers` 一致 |
| `get_memory` | `id`（str，必填；相对 vault 的路径，如 `memory/facts/local-model-port.md`） | 单条详情：`id`/`title`/`tags`/`verified`/`freshness`/`content`/`path`/`warnings`，`freshness` 按当前日期现算；不存在返回错误。与 `GET /memories/{id}` 一致 |
| `freshness_report` | 无 | 保鲜报告：每条记忆的 `verified`/`age_days`/`freshness` 与汇总计数，按当天现算。与 `GET /freshness` 一致 |

### 资源一览（只读 resources，默认注册）

三类只读资源（`resources/list` 返回两个静态资源 + 一个 `resources/templates/list` 模板），内容为 JSON、与对应只读工具逐字段一致；写开关关/开都注册，均为只读、不改库：

| 资源 URI | 模板 | 内容与语义 |
|---|---|---|
| `memlayers://layers` | 静态 | 四层记忆概览：每层条目数与字符占用，L0 拆 `KERNEL.md` / `user.md` 子项配额与占用率。与 `list_layers` 工具、`GET /layers` 一致 |
| `memlayers://freshness` | 静态 | 时间轴保鲜报告：按**当前日期现算**每条记忆的 `verified`/`age_days`/`freshness` 与汇总计数，保鲜状态不落盘。与 `freshness_report` 工具、`GET /freshness` 一致 |
| `memlayers://memory/{+id}` | 模板 | 按 id（相对 vault 的路径，可直接写斜杠如 `memlayers://memory/memory/facts/local-model-port.md`，也支持 `%2F` URL 编码）读单条详情：`id`/`title`/`tags`/`verified`/`freshness`/`content`/`path`/`warnings`，`freshness` 按当前日期现算；不存在返回明确错误。与 `get_memory` 工具、`GET /memories/{id}` 一致 |

### 口径（原样透传，不二次加工）

- **冲突以 `preferred` 为准**：冲突对双命中时两条都保留，`conflict_group` 标记分组、`preferred` 指向 verified 较新者，其余为被取代条目；`ask_memory` 在回答与引用中标注该关系。
- **`low_confidence` 即拒答**：为真表示库内证据不足，`ask_memory` 确定性拒答「不知道」并附带最接近出处，**不得编造或补全**；`search_memories` 命中带 `low_confidence` 时同样只作线索、不得当作确定结论。
- 无索引时报明确错误（不是空结果），先建索引再调 `search_memories` / `ask_memory`。

### 写工具（默认关闭，`MEMLAYERS_MCP_WRITE=1` 启用，M12 新增、M15 补摄入两件）

写工具**默认关闭**：启动子进程时环境变量 `MEMLAYERS_MCP_WRITE` 未设或不为 `1`（`0`、`true` 等都算关）时，`tools/list` 仍只有上面五件只读工具；只有 `MEMLAYERS_MCP_WRITE=1` 才额外注册五件写工具（共十件：M12 的 `feed_memory` / `dream_preview` / `dream_apply` + M15 的 `ingest_url` / `list_pending`）：

```json
"env": { "MEMLAYERS_MCP_WRITE": "1" }
```

| 工具 | 参数 | 返回语义与口径 |
|---|---|---|
| `feed_memory` | `text`（str，必填）；`title`（str，可选）；`apply`（bool，默认 `true`） | 投喂一条记忆，薄封装 `run_feed`，与 `POST /feed` 逐字段一致。判定口径：规则引擎顺序命中即停（易腐值 → L1 facts；约束/偏好祈使 → L0 候选 `kernel/KERNEL.md`；流程/步骤 → L1 procedures；长文 >800 字或链接+出处 → L2 references；其余一句话事实 → L1 facts；判不了 → inbox）。**写入范围**：只写沙盒副本（源 vault 只读，`POST /sandbox/reset` 可恢复）；`apply=false` 只判定不落盘；L0 满时只返回挤掉建议、不自动挤也不写入 |
| `dream_preview` | `ids`（list[str]，可选；省略自动检测，显式必须正好两条条目 id） | dream 归并只读预览（不落盘、不改库）：返回 `conflict`/`mode`/`conflicts`/`rewrites`/`affected_files`/`files(diff)`/`warnings`/`fingerprint`，`applied` 恒为 `false`，与 `POST /dream/preview` 一致 |
| `dream_apply` | `expected`（str，可选，但**应当传**：`dream_preview` 返回的 `fingerprint`）；`ids`（list[str]，可选；与预览时保持一致） | dream 归并应用（薄封装 `run_dream_apply`，与 `POST /dream/apply` 同锁同重检、逐字段一致）：在写锁内重跑冲突检测并比对 `expected`，指纹不符（预览后冲突消失/新增、目标文件被改）报错拒绝且**零改写**（对应 REST 的 `409`），需重新预览后再应用；指纹命中才改写目标条目（原句改写 + `verified` 更新），**只写沙盒副本**（源 vault 只读，`POST /sandbox/reset` 可恢复）。省略 `expected` 时按当前最新方案应用（兼容路径，不推荐） |
| `ingest_url` | `url`（str，必填，`http/https` 链接） | M15 摄入建任务（薄封装 `POST /ingest`，与 REST 同口径）：网页抓取抽正文 / 音视频链接走下载+转录 → 提炼（LLM 或摘录式降级）→ 预检（相似/冲突只标注）→ 落成 `status=pending` 任务，**不写入记忆库**；任务与候选存 `.sandbox/ingest/`。失败返回中文错误（含 `stage`/`code`/`hint` 降级提示）。**只建任务，不提供 approve/discard**——批准留给人 |
| `list_pending` | 无 | M15 待审任务摘要列表，与 `GET /ingest?status=pending` 同字段（`id`/`status`/`title`/`mode`/`suggested_layer`/`similar_count`/`conflict_count`/`duration_ms` 等）。只读；**不提供 approve/discard** |

推荐流程（带指纹对账，避免预览后状态已变导致盲改）：

1. `dream_preview`（`ids` 可选）→ 核对返回的 `conflicts` / `files` diff / `affected_files`，记下 `fingerprint`；
2. 把该 `fingerprint` 原样传入 `dream_apply(expected=..., ids=...)`；
3. 若报错提示「预览后状态已变更」：说明期间库已被改动（冲突消失/新增或目标文件被改），**未改写任何文件**，重新 `dream_preview` 核对后再 apply；成功后再次 `dream_preview` 应为 `conflict=false`。

风险与边界：

- **写工具是显式 opt-in**：默认五件只读，不存在误写；开启后客户端可自主投喂与归并（只落沙盒副本，源 vault 永远只读），不提供 `/sandbox/reset` 工具，删改全库仍需人工走 REST。
- **M15 摄入工具不越权**：`ingest_url` 只建待审（`pending`）任务、`list_pending` 只读摘要，二者都**不暴露 approve/discard**——是否入库必须由人在网页面板、REST `POST /ingest/{id}/approve` 或 CLI 里确认（工具描述与 server instructions 已写明）。
- **feed 写与 dream apply 共用一把写锁**（`backend/write_lock.py`）：进程内 `WRITE_LOCK`（`threading.RLock`，可重入）+ 沙盒目录跨进程文件锁（默认 `.sandbox/.memlayers-write.lock`，Windows `msvcrt.locking` / POSIX `fcntl.flock`），REST、MCP、CLI 三入口同一把，并发写串行、不会交错改写；等锁超时（`MEMLAYERS_LOCK_TIMEOUT`，默认 10 秒）返回明确中文错误（REST 503 / MCP ToolError / CLI 退出码 1），不死等。
- **`dream_apply` 必须带 `dream_preview` 的 `fingerprint`**：`dream_apply` 内部复用 `run_dream_apply`，与 REST `POST /dream/apply` 同锁同重检；预览后状态已变会被拒绝（REST 为 `409`）且不改写任何文件，须重新预览后再应用。省略 `expected` 仅保留兼容，不建议客户端走该路径。

### 真客户端验收（Antigravity，2027-01-01）

维护者本机用 Antigravity 按下面的 stdio 配置挂载 `memlayers`（默认 `sample-vault/`，索引已建），由真客户端发起三题，结果全部符合口径：

| 题目 | 实测结果 |
|---|---|
| 冲突题「本地端口到底是 11434 还是 8080？」 | 回答以 `preferred` 条目为准，给出 **8080**，并标注被取代的旧条目 |
| 无依据题（问样本库没有的字段） | `low_confidence=true`，明确回答「不知道」，不编造 |
| `freshness_report` | 分布 fresh 7 / aging 2 / stale 2 / missing 1（样本库 12 条，按当天现算） |

> 验收只针对 `sample-vault/` 虚构样本；工具返回的冲突/保鲜/拒答语义与 REST `/search`、`/ask`、`/freshness` 完全一致（见上文「口径」）。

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

> 提醒：MCP 侧默认只有只读工具（`MEMLAYERS_MCP_WRITE=1` 才多五件写工具，且只写沙盒副本）；指向真实库前请确认该目录无其它写入方，用 `MEMLAYERS_INDEX_PATH` 指向独立索引文件可避免与演示索引混用。写工具默认关闭，开启后用 `MEMLAYERS_SANDBOX_DIR` 指向真实库的沙盒副本，源 vault 不会被改写。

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

## 安全说明

- **默认仅本机可用**：服务默认只监听 `127.0.0.1`，不设 token 时所有接口对回环地址开放，适合本地个人使用与演示。
- **暴露到网络必须设 token**：把 `MEMLAYERS_HOST` 设为非 loopback 地址（如 `0.0.0.0` 或局域网 IP）前，必须设置 `MEMLAYERS_TOKEN`；否则 `python -m backend.app` 会直接打印错误并拒绝启动（退出码 2）。
- **设了 token 之后**：所有 API 路由（`/layers`、`/memories`、`/freshness`、`/feed`、`/dream/*`、`/sandbox*`、`/index/*`、`/search`、`/ask`、`/ingest*`）要求请求头 `Authorization: Bearer *** `401`（带 `WWW-Authenticate: Bearer`）。静态页面 `/` 与 `GET /health` 保持豁免，页面可直接打开；前端从 `localStorage` 的 `memlayers_token` 读取 token 并带上请求头，首次遇到 `401` 会弹窗让填入并记住（刷新生效）。命令行调用示例：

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
- **注意事项**：
  - 启动闸门读取的是 `MEMLAYERS_HOST` 环境变量；若改用 `uvicorn backend.app:app --host 0.0.0.0` 绕过 `python -m backend.app`，闸门不会生效，请自行同时设置 `MEMLAYERS_TOKEN`（或一并设 `MEMLAYERS_HOST`）。
  - `/docs` 与 `/openapi.json` 只暴露接口描述，不包含记忆数据，未纳入令牌保护。
  - 需要 HTTPS 时请放在反向代理（Nginx/Caddy 等）后终止 TLS，Bearer token 在明文 HTTP 上可被链路抓包。

## License

MIT
