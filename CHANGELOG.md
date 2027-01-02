# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## 未发布 — 优化段4+5：写后索引自动增量同步 + 小清理（2027-01-03）

写沙盒后检索看不到新内容的断点补齐：feed / dream_apply / approve 写完自动对受影响文件做单文件增量索引更新，失败标记 dirty 由检索前自动刷新兜底；MCP 写开关下新增手动 `rebuild_index` 工具。

- **写后单文件增量同步**（`backend/indexer.py`、`backend/app.py`）：`rebuild_index` 新增 `paths` 参数（只解析并重算指定相对路径的 chunk、向量与语义画像，不扫全库），新增 `update_index_files` 单文件增量入口；`POST /feed`、`POST /dream/apply`、`POST /ingest/{id}/approve`（REST / MCP `feed_memory` / MCP `dream_apply` / CLI `approve` 全部走同一核心）写入成功后自动调用 `sync_index_paths`，返回体新增 `index_sync` 字段（`status=updated` 带 `rebuilt_files`/`rebuilt_chunks`/`changed_paths` 等真实增量结果；索引尚未建立时 `status=skipped`，不顺手全量建库）。其余未受影响文件 hash 与向量保持不动。
- **增量失败不回滚写入 + dirty 兜底**：增量同步任何异常只标记 dirty（索引同级 `<index>.dirty` 文件，记录受影响路径与错误原因，原子写入），写入本身保留，`index_sync.status=dirty` 且 `warnings` 附中文明示；`run_search` / `run_ask`（含 MCP `search_memories` / `ask_memory`）检索前检测到 dirty 会先按标记路径自动增量刷新并清除标记，刷新仍失败则返回明确错误（REST 400 / MCP ToolError）且保留标记；`POST /index/rebuild` 成功后清除标记。
- **MCP 手动兜底入口**：`MEMLAYERS_MCP_WRITE=1` 时新增 `rebuild_index` 工具（复用 `POST /index/rebuild`，无参数、同字段），描述写明只操作索引不改笔记、用于外部改文件或 dirty 自动刷新失败后的兜底；默认只读面不变（开关关闭仍只有五件只读工具），写工具由五件变六件、合计十一件；`feed_memory` / `dream_apply` 工具描述与 server instructions 同步写明写后自动增量同步与 `index_sync` 语义。
- **CLI 回执**：`ingest_cli approve` 增加索引同步结果行（已增量同步的文件/chunk 数、dirty 原因或 skipped 说明）。
- **测试与文档**：新增 `tests/test_index_sync.py` 10 例（REST /feed 写后立即可检索且只重算单文件 + 语义画像落库、REST /dream/apply 改写后旧值消失新值可检索、REST/CLI approve 写后同步、MCP feed_memory / dream_apply 写后同步、增量失败保留写入并标记 dirty 后检索前自动刷新恢复、dirty 刷新仍失败明确报错保留标记且手动重建清标记、`update_index_files` 只动目标路径/无变更跳过/删除清 chunk、MCP `rebuild_index` 仅写开关下注册且描述与调用口径正确）；`tests/test_m12_write.py` 与 `tests/test_m15.py` 的写工具集合断言同步为六件/十一件。全量 **334** 个 pytest 用例通过（324 → 334），`ruff check backend tests eval` 无告警；README 中英文版（REST/MCP 工具表、写后同步小节、环境变量、已知限制）与落地页测试数/工具数同步更新。
- **小清理**：确认工作区两个未跟踪残留无用后删除——`.json`（GitHub API 返回的 `refs/tags/v0.2.0` ref 响应快照）与 `memlayers_run.log`（uvicorn 本地启动请求日志）；未跟踪残留不进仓库历史。

## 未发布 — 优化段3：真正的异步摄入（2027-01-02）

媒体摄入不再卡住 HTTP/MCP：音视频档（下载/抽音频/ASR 转写/提炼/预检）改后台线程执行，POST /ingest 立即返回任务，前端待审区轮询进度。文本/网页档保持同步（`execution=sync`），行为与旧版一致；两种档位由 `execution` 字段明确区分。

- **异步执行（`backend/ingest.py`、`backend/media.py`）**：媒体档 `POST /ingest` 只做输入校验（url/media_file 三选一、media_file inbox 校验）就建 `status=running` 任务并立即返回，响应含 `execution=async`、`current_stage`（首阶段 `download`）、`worker_pid` 与初始 `stages`（running 占位）。后台线程（标准库 `threading`，无外部队列依赖）按 `media.run_media_pipeline` 的阶段事件实时更新任务 JSON：`stage_start` 写 running 占位、`stage_end` 写 `done/skipped/failed` 与 `duration_ms/detail`，`current_stage` 跟随当前阶段；随后 refine/precheck 同样逐阶段写入，完成转 `status=pending`（待审）。`save_task` 改为临时文件 + `os.replace` 原子替换并加进程内读写锁（跨进程 `PermissionError` 短重试），轮询读不到半截 JSON、Windows 上不因读写竞争丢写。
- **状态机与轮询**：任务状态 `running → pending / failed`，`pending → approved / discarded`。`GET /ingest/{id}` 对 running 任务实时补 `elapsed_ms`（按 `created_at` 现算，不落盘）；`GET /ingest` 新增 `status=running` 过滤，摘要带 `current_stage`/`elapsed_ms`。running 任务拒绝 approve/discard（409，提示先轮询）；失败留档 `status=failed` + `error{stage,code,message,hint}` + 失败阶段（`stages[]` 中该阶段 `status=failed` 并带原因），空转录为 `empty_transcript`，后台未预料异常兜底 `internal_error` 不让任务卡在 running。
- **重启不假装在跑**：`recover_stale_tasks()` 与应用 `lifespan` 启动扫描把 `running` 且后台执行者已不在（跨进程用 `worker_pid` + Windows `OpenProcess`/POSIX `kill 0`，本进程查活跃线程表）的任务标 `failed`，`error.code=interrupted`、`error.stage` 为最后阶段、其 running 阶段改 failed 并保留已完成阶段耗时；读取路径（`GET /ingest/{id}`、`GET /ingest`）同样惰性恢复，且先重读磁盘再判定，避免把刚写完终态的任务误标失败。
- **前端待审区轮询**：`running` 任务渲染蓝色进度卡（当前阶段 + 已用耗时 + 阶段进度，无确认/丢弃按钮）；存在 running 时每 1.5s 重拉列表与详情，全部完成自动刷新为待审/失败卡片并在反馈行提示「后台任务完成」；无 running 即停止轮询。390px 窄屏样式不变。
- **MCP / CLI**：`ingest_url` 媒体链接立即返回任务 id、`status=running` 与 `poll` 字段（`status_url`、`interval_ms=2000`、`hint` 说明用 `GET /ingest/{id}` 轮询、`list_pending` 不含 running），网页链接仍同步 `pending` 且不带 `poll`；CLI `add` 媒体任务默认输出 running/当前阶段与 `show` 轮询提示，新增 `--wait`/`--timeout` 等完成后再输出，`list --status running` 与 `show` 显示当前阶段与已用耗时。
- **测试与文档**：新增 `tests/test_async_ingest.py` 8 例（立即返回 + 阶段实时更新 + 轮询到 pending、异步失败留档与 running 期间 approve/discard 409、死 pid/同进程孤儿重启标记、lifespan 启动恢复且不误伤活任务、文本/网页同步口径、MCP 媒体 poll 提示与网页同步、CLI add running 与 --wait）与前端轮询关键路径断言（running 卡片/REVIEW_POLL_MS/自动刷新）；`tests/test_media.py` 按异步契约改为轮询断言，`tests/test_ingest.py` 的媒体流分支同步更新。全量 **324** 个 pytest 用例通过，`ruff check backend tests eval` 无告警；README 中英文版（API 表、任务字段、异步口径、降级三档、前端/CLI/MCP、已知限制）与落地页测试数同步更新。

## 未发布 — 优化段1：语义画像预计算进索引（2027-01-02）

把语义冲突检测的条目画像从「每次查询扫描正文现算」改为「建索引时预计算落库、查询直接读库比对」。

- **画像落库**（`backend/dream.py`、`backend/indexer.py`）：新增 `SemanticProfile`（标题主题词 `title_tokens` / 主题词 `keywords` / 具名键 `keys` / 正负从句 `neg`·`aff`）与 `build_semantic_profile` / `semantic_profile_to_dict` / `semantic_profile_from_dict`；索引库新增 `semantic_profiles` 表（每篇一行，正文与标题口径与检索时从 chunk 重建的条目一致），全量建库与增量重建同步写入，删除/变更篇的画像随 chunk 一并清理，meta 记录 `semantic_profile_version=1`。
- **查询读库**（`backend/search.py`）：`_mark_conflicts` 只查 chunk 元数据 + 直接读 `semantic_profiles` 比对，不再为语义冲突扫描全部条目正文；单值冲突仅对 L0/L1 条目加载正文，补入条目按需读取该路径 chunk。
- **旧索引兼容**：旧索引无 `semantic_profiles` 表（或个别行缺失/损坏）时，查询对该篇降级现算、不报错且冲突结果一致；`POST /index/rebuild` 在文件 hash 全命中时也会只补建缺失/过期画像（不重算 embedding）。
- **口径不变**：公开集 v1.1（32 题）与私有集 20 题聚合指标全部与 v0.5.0 基线一致（冲突 1.0、拒答 1.0 / 关键字与 vector 私有 0.75、Recall@5 与引用正确率不变）。
- **延迟（p50）**：私有库 53 条 / 927 chunk，keyword / hybrid / vector 由 **50.24 / 63.79 / 65.23 ms 降至 18.27 / 24.21 / 23.67 ms**（语义冲突检测引入前为 12.09 / 27.1 / 22.5 ms）；公开样本库 14 文件 / 15 chunk 为 **4.56 / 9.79 / 9.52 ms**。
- **测试与文档**：新增 4 例（画像持久化字段、增量更新/删除画像、旧索引缺表降级现算 + 自动回填且不重算向量、单行缺失降级/回填），全量 **313** 个 pytest 用例通过，`ruff check backend tests eval` 无告警；公开集结果写入 `eval/results/m9-semantic-profile.json`，`docs/eval-log.md`、README 中英文版延迟数字与已知限制同步更新。

## v0.5.0 — 冲突补全 + 真实库私有集评估 + MCP 只读资源（2027-01-01）

三段攒版一起收口：① 检索冲突处理——dream 单值冲突从「只认端口」扩到版本 / 日期 / 价格 / 主机五类，新增只读语义冲突检测（同主题同具名键正负对立）与冲突对补入（命中一方而另一方不在 top-k 时补到末尾、不计排名），公开评估集扩到 v1.1（32 题），据公开 + 私有分布复核低置信阈值（hybrid 0.054 → 0.048）；② 真实库私有集评估——在一份私有笔记库的只读快照上跑 20 题私有集，只公布聚合数字与口径，题目与条目内容不进仓；③ MCP 默认新增只读 resources（layers / freshness / memory 模板）、写路径改为进程内 + 跨进程文件锁（REST / MCP / CLI 共用一把）、摄入待审区补齐截图；依赖迁到 `httpx2==2.18.4`，消除 `StarletteDeprecationWarning`。公开集 v1.1 新基线：hybrid / vector Recall@5 0.9444、引用正确率 0.9259、拒答 1.0、冲突 1.0（keyword 0.9259 / 0.8889 / 1.0 / 1.0，旧 30 题子集同口径复跑无回退）；私有集 20 题（仅聚合）：冲突正确率三模式 0 → 1.0、hybrid 支持题误拒 2 → 0、Recall@5 与拒答率持平（keyword / vector 拒答 0.75 如实保留），语义冲突在私有 53 条中检出 2 对且均为期望冲突对、额外候选 0。全量 **309** 个 pytest 用例通过，`ruff check backend tests eval` 无告警。

### 已知限制

- **抖音链接需 Cookie**：链接直投常被 Cookie 墙拦下（`cookies_required`），本版不抓 cookie、不自动登录、不做反爬对抗，请走降级路径手动投喂（`text` 或 `media_file`）；
- **ASR CPU 约 1× 实时**：本地 faster-whisper `large-v3` 默认 CPU `int8`（6GB 显存放不下），长音频同步耗时长（实测 235s 音频 ≈ 227.7s）；
- **approve 不暴露给 MCP**：MCP 只有 `ingest_url` / `list_pending`，批准入库必须由人在网页面板、REST 或 CLI 确认；
- **语义冲突检测有延迟代价**：每次查询要扫描条目正文画像并与 top-k 条目比对，私有库（53 条 / 927 chunk）p50 延迟由 12.09 / 27.1 / 22.5 ms 升至 50.24 / 63.79 / 65.23 ms（keyword / hybrid / vector），公开样本库（14 文件 / 15 chunk）仍为毫秒级（3.64 / 10.03 / 9.5 ms）；后续可把条目语义画像预计算进索引来降延迟；
- **语义冲突宁漏勿错杀**：只认同主题（主题词重合 ≥4）+ 同具名键 + 正负对立 + 对立从句提及对方标题主题词，归档 / 会话 / 快照 / 画像 / 索引 / 变更日志不作冲突源；同类型多值、同向表述、擦边提及不标，漏检换取 0 误报（合成负例 0，私有 53 条检出 2 对均为期望冲突对）；
- **私有集无依据拒答不硬调**：keyword / vector 私有拒答率仍 0.75（各 1 题漏拒）——要拦它会拖掉公开集指标，覆盖率阈值 0.65 与 vector 距离 0.558 维持不动；hybrid 阈值 0.054 → 0.048 只用于救回私有 2 道被误拒的支持题（公开拒答率 1.0 不变）。

### 优化段3：MCP 只读 resources + 跨进程写锁 + 摄入待审区截图

- **MCP 只读资源**（`backend/mcp_server.py`）：默认注册三类只读 resources——`memlayers://layers`、`memlayers://freshness`（静态）与 `memlayers://memory/{+id}`（模板，id 可直接写相对路径斜杠或 `%2F` 编码）；内容复用 `api.get_layers` / `get_freshness` / `get_memory`，与对应工具及 REST 逐字段一致（JSON）；保鲜语义带出——资源描述写明按当前日期现算，freshness 内容含 `at`/`age_days`/`freshness`；写开关 `MEMLAYERS_MCP_WRITE` 不影响资源注册（关/开都注册），工具数与写开关口径不变（五件/十件）；条目不存在抛 `ResourceError`，错误信息保留「记忆不存在」。
- **跨进程写锁**（`backend/write_lock.py`）：进程内 `RLock` 保留（可重入），外加沙盒目录同级文件锁（默认 `.sandbox/.memlayers-write.lock`，`MEMLAYERS_LOCK_FILE` 可覆盖；Windows 用 `msvcrt.locking`、POSIX 用 `fcntl.flock`，非阻塞抢锁 + 50ms 轮询）；等待超过 `MEMLAYERS_LOCK_TIMEOUT`（默认 10 秒）抛 `LockTimeoutError`，文案含等待秒数、锁文件路径与调大超时的提示，不死等；REST 映射 503（`/feed`、`/dream/preview`、`/ingest/{id}/approve` 等，中文 detail），MCP 写工具转 `ToolError`，CLI `approve`/`discard` 退出码 1 并打印中文错误；REST / MCP / CLI 三入口共用同一把（均走 app 函数内的 `write_lock()`）；锁文件在沙盒 vault 之外，`POST /sandbox/reset` 不误删。
- **测试**：新增 `tests/test_mcp_resources.py` 5 例（静态/模板资源注册、写开关两态、内容与工具逐字段一致、保鲜语义与描述、memory 斜杠/编码/缺失报错、真实 stdio 子进程）；`tests/test_lock_file.py` 7 例（双进程互斥日志顺序、超时明确报错与环境变量生效、REST 503、MCP ToolError、CLI 退出码 1、进程内可重入与异常后释放）。全量 **309** 个 pytest 用例通过，`ruff check backend tests eval` 无告警。
- **截图与文档**：`docs/assets/review.png`（1280×940 真实页面「摄入待审」面板，仅 `sample-vault/` 合成内容 + 2 条合成文本待审任务）；README 新增「摄入待审区」截图节、MCP「资源一览」表、环境变量 `MEMLAYERS_LOCK_TIMEOUT` / `MEMLAYERS_LOCK_FILE` 与跨进程写锁口径；落地页新增演示 03「摄入待审区」（五段真实界面）、功能卡片同步 MCP resources / 跨进程写锁 / 摄入待审区，测试数 297 → 309。

### 语义冲突标注 + 冲突对补入 + 无依据阈值复核

- **语义冲突候选**（`backend/dream.py` `detect_semantic_conflicts`）：在单值冲突（端口/版本/日期/价格/主机）之外新增只读语义冲突检测——同主题（主题词重合 ≥4）+ 同具名键（英文标识符/引号内术语）正负对立（停用/弃用/不再/不要加 vs 当前/实际使用/默认已带）+ 对立从句提及对方标题主题词；归档/会话/快照/画像/索引/变更日志不作冲突源。verified 不同取较新者为 preferred，verified 相同取宣告停用/改动一方。字段兼容原有 `conflict_group` / `preferred` / `conflict_with`，新增 `conflict_kind`、`conflict_supplement` 与响应 `conflict_supplement_count`。
- **冲突对补入**（`backend/search.py`）：命中冲突一方而另一方不在 top-k 时，以 `conflict_supplement=true`、`score=0.0` 追加到结果末尾，不占 top-k 名额、不参与覆盖率与 Recall@5/引用正确率，仅参与冲突处理正确率判定；双方都在 top-k 时只标注。
- **合成样本与评估集扩题**：`sample-vault/memory/facts/` 新增 2 篇部署策略合成笔记（旧 `rolling-restart` 被新 `blue-green` 停用替代，无单值冲突）；公开评估集 `eval/eval-set.json` v1.0（30 题）→ v1.1（32 题：12/8/7/5，新增 C31/C32 语义冲突题）；`eval/run_eval.py` 默认题量分布同步，补入条目不计 top-5 口径。
- **阈值复核**（公开集 + 私有集分布）：`LOW_CONFIDENCE_HYBRID_MIN_SCORE` 0.054 → 0.048（私有集 2 道支持题误拒 0.048538/0.049043 恢复；公开集拒答率 1.0 不变）；keyword 0.027 / vector 距离 0.558 / coverage_min 0.65 复核后维持，未能同时压低私有集无依据漏拒的原因与两边分布数字均记入 `docs/eval-log.md`。
- **结果**：公开集 v1.1 新基线（32 题，2027-01-01）：keyword Recall@5 0.9259 / 引用 0.8889 / 拒答 1.0 / 冲突 1.0；hybrid 0.9444 / 0.9259 / 1.0 / 1.0；vector 0.9444 / 0.9259 / 1.0 / 1.0（旧 30 题子集同口径复跑无回退）。私有集 20 题（聚合）：冲突正确率 0 → 1.0（三模式）、hybrid 支持题误拒 2 → 0、Recall@5 与拒答率持平（keyword/vector 拒答 0.75 如实保留）；语义冲突误报实测 0（私有 53 条检出 2 对，均为期望冲突对；合成负例 0）。
- **验证**：全量 **297** 个 pytest 用例通过；`ruff check backend tests eval` 无告警；提交前隐私扫描 0 命中。

### 评估集校验可配置 + 真实库私有集聚合跑分

- **校验可配置**（`eval/run_eval.py`）：`validate_eval_set` 新增 `expected_counts` / `expected_total` 参数，CLI 新增 `--expected-counts cat=n,...` 与 `--expected-total`，题量与类型分布不再写死 30 题 / 12-8-5-5；不传参数时默认口径与公开集 v1.0 完全一致（`eval/sweep_m7.py` 调用不受影响）。
- **测试**：`tests/test_eval.py` 新增 `test_validate_eval_set_custom_counts_and_total`、`test_parse_category_counts`，覆盖默认口径不变、自定义分布/总数通过、分布不符报错与非法输入拒绝。
- **真实库私有集评估**（`docs/eval-log.md`「真实库私有集」）：在一份私有真实笔记库的只读快照上跑 20 题私有集（事实 8 / 跨篇 5 / 冲突 3 / 无依据 4，样本池 50 篇，基准日 2027-01-01，k=5 / RRF k=30 / stale 0.85 / coverage_min 0.65 / bge-small-zh-v1.5 512 维 / 927 chunk），只公布聚合数字与口径，题目、期望路径与条目内容不进仓。三模式结果：keyword Recall@5 0.9062 / 引用 0.5625 / 拒答 0.75；hybrid 0.875 / 0.625 / 1.0；vector 0.7812 / 0.3125 / 0.75；冲突正确率三模式均 0（语义型冲突对未被自动冲突检测识别）。README 评估表下方加一行指向该节。

### dream 冲突检测扩展：端口之外支持版本 / 日期 / 价格 / 主机

- **多类型可判定值**（`backend/dream.py`）：冲突判定从「仅端口」扩展为同主题同类型「单值对单值」且归一化后值不同——新增 `version`（版本号：`版本 v1.2.0` / `version 1.2.0` / `v` 前缀）、`date`（日期：`截止日期：2027-01-31` / `2027年2月1日`）、`price`（价格/金额：`¥199/月`、`2500 元/年`、`$2,000/年`、`2 万元`）、`host`（IP/主机名：IPv4 字面量、`主机 api.example.com`）。值必须带明确上下文（关键词标注 / 货币符号或单位 / `v` 前缀 / IP 字面量），正文裸日期、小数、容量数字不收。同义写法归一化比较（`v1.2.0` = `1.2.0`、`2027-01-31` = `2027年1月31日`、`¥199/月` = `199 元/月`）不误报；同类型多值不参与自动检测（宁漏勿错杀）；一对比对命中多类型时按 `port → version → date → price → host` 只记首个类型。
- **口径不变**：主题词重合 ≥2 门槛、`preferred` 以 `verified` 较新者为准、`/dream/preview` 的 `fingerprint` 与 `/dream/apply` 写锁内重检均未改；`conflicts[].kind` / `rewrites[].kind` 输出值类型名，检索冲突标注 `conflict_group` 前缀同步为 `port:`/`version:`/`date:`/`price:`/`host:`。
- **摄入预检同步**（`backend/ingest.py`）：`precheck.conflicts[].topic` 复用同一提取与归一化口径（原端口用例仍输出 `port`），只标注不拦截。
- **测试**：新增 `tests/test_dream_values.py` 30 例——五类值提取与归一化、逐类自动检测与整句改写（不留补丁 + `verified` 更新）、显式 ids 非端口冲突、非端口冲突 `fingerprint` 随值/文件变化、误报控制（正文裸日期、小数、容量数字、主题重合不足、同类型多值、同值异写、L2/L3 不参与、同对多类型优先级、样本库仅命中端口冲突对回归）。全量 **293** 个 pytest 用例通过，`ruff check backend tests eval` 无告警。`sample-vault/` 未改动（无新增冲突样本对），`eval/eval-set.json` 与评估基线数字不变，故 `docs/eval-log.md` 不追加新基线。
- **文档**：README「dream 归并 / 沙盒与读写口径 / 摄入预检」、`docs/M3-后端API设计.md` 冲突判定与测试节同步；落地页测试数 263 → 293。

### httpx → httpx2 迁移

- **依赖锁版本**：`requirements.txt` / `pyproject.toml` 的 `httpx==0.29.0` 换为 `httpx2==2.18.4`（Starlette 1.11 的 `TestClient` 与 `mcp==2.4.1` 均要求 `httpx2`）；`backend/answer.py` 与 `tests/test_ask.py` 改用 `httpx2`（MockTransport / 超时 / `HTTPStatusError` 行为不变）。
- **验证**：`pytest -q tests/test_dream.py tests/test_ask.py -W error::starlette.exceptions.StarletteDeprecationWarning` 36 例通过，`starlette.testclient` 实际加载 `httpx2`，不再出现 `StarletteDeprecationWarning`。

## v0.4.0 — 写工具 + 内容摄入流水线（2027-01-01）

本版把 MCP 写工具（M12）与第三期内容摄入流水线（M13 摄入后端 + M14 音视频 + M15 摄入待审）一起收口：写工具默认关闭、写路径共用一把进程内锁、dream apply 前重检；摄入覆盖文本/网页/音视频（yt-dlp + 本地 faster-whisper），先审后入，前端待审区 / CLI / MCP 三处入口口径一致，**批准权始终留给人**。

### 已知限制

- **抖音链接需 Cookie**：链接直投常被 Cookie 墙拦下（`cookies_required`），本版不抓 cookie、不自动登录、不做反爬对抗，请走降级路径手动投喂（`text` 或 `media_file`）；
- **ASR CPU 约 1× 实时**：本地 faster-whisper `large-v3` 默认 CPU `int8`（6GB 显存放不下），长音频同步耗时长（实测 235s 音频 ≈ 227.7s）；
- **approve 不暴露给 MCP**：MCP 只有 `ingest_url` / `list_pending`，批准入库必须由人在网页面板、REST 或 CLI 确认；
- **dream 只认端口**：冲突检测仅识别「同主题不同端口值」，其他类型的冲突不自动改写。

### M15 摄入待审：前端待审区 + CLI + MCP ingest 工具

给 M13/M14 的摄入后端补上三个审核入口：网页面板、CLI、MCP（仅写开关开时注册），三处口径与现有 `/ingest*` API 完全一致——建任务只进 `pending`，人工 `approve` 才落沙盒，**批准权始终留给人**。不改摄入后端语义。

#### 新增

- **前端待审区**（`frontend/index.html`）：页面「投喂判定」下方新增「摄入待审」玻璃面板，沿用液态玻璃 token 与现有 `authFetch`/401 令牌弹窗。`GET /ingest` 取列表 + 逐条 `GET /ingest/{id}` 取详情，待审卡片展示标题、候选要点、来源、mode 徽标（`llm`/`extractive` + `degrade_reason`）、建议层级、相似与冲突标注（`precheck.similar` 路径+分数、`conflicts` 说明）、阶段耗时（`stages[]`）；「确认入库」调 `POST /ingest/{id}/approve` 并在成功后刷新四层板/条目表/保鲜计数，「丢弃」调 `POST /ingest/{id}/discard`。空态明确提示；`failed` 任务不隐藏，红色卡片展示错误码、失败阶段、原因与降级提示（`error.code/stage/message/hint`）及已耗阶段。390px 单列不溢出（卡片头部纵向排布、按钮平分、长 URL/路径 `overflow-wrap: anywhere`）。
- **CLI**（`backend/ingest_cli.py`，`python -m backend.ingest_cli`）：直连后端逻辑、不经 HTTP——`add <url|text> [--title]` 复用 `app.post_ingest`（`http(s)://` 开头按 url，其余按 text）、`list [--status pending|approved|discarded|failed|all]`（默认 pending）、`show <id>`（要点/来源/预检相似冲突明细/阶段耗时/failed 错误码+降级提示/审批与丢弃回执）、`approve <id>` 复用 `app.approve_ingest`、`discard <id>` 复用新抽出的 `app.discard_ingest`（REST 路由同函数，语义不变）。中文简洁输出，退出码 0 成功 / 1 失败；错误文案与 REST 同口径（404/400/409、抓取失败带错误码与降级建议）。
- **MCP ingest 工具**（`backend/mcp_server.py`）：仅 `MEMLAYERS_MCP_WRITE=1` 时注册两件——`ingest_url(url)` 薄封装 `POST /ingest` 只建 `pending` 待审任务（不写记忆库），`list_pending()` 薄封装 `GET /ingest?status=pending`。**不暴露 approve/discard**：工具描述与 server instructions 写明「批准留给人（网页面板 / REST / CLI）」；开关关仍五件只读、开关开为十件（只读五件 + 写工具五件，M12 三件 + M15 两件）。
- **测试**：新增 `tests/test_m15.py` 14 例——CLI add（文本/url 识别/不落盘/源 vault 零改动）、抓取失败中文错误+退出码、list 状态过滤与空态、show 详情、approve 落沙盒与计数 +1、discard 不写库、404/400/409 错误文案、真实 `python -m backend.ingest_cli` 子进程；MCP 开关注册（关五件/开十件）、无 approve/discard 工具名、描述写明批准留给人、`ingest_url` 建 pending 与 REST 一致且不写库、抓取失败转 ToolError 带降级提示、`list_pending` 与 REST 逐字段一致；`tests/test_frontend.py` 补 3 例（待审区锚点与卡片要素、API 接线与 failed 卡片、390px 溢出防线）；`tests/test_m12_write.py` 工具数断言同步为五件/十件。全量 **263** 个 pytest 用例通过，`ruff check .` 无告警。
- **实测**（2027-01-01，真实 uvicorn + 390px 视口浏览器）：文本摄入 2 条 pending + 音视频 404 链接 1 条 failed（`not_found` + 降级提示）在 390px 视口下渲染 3 张卡片、`scrollWidth == innerWidth == 390`、无任何元素横向溢出；点「确认入库」→ `已确认入库：memory/facts/e2e-待审一-待确认.md（仅沙盒副本）`，卡片移除、记忆总数 12→13；点「丢弃」→ 状态 `discarded`、未写入记忆库；移除失败任务后点「刷新待审」→ 空态可见；CLI 实测 `add → show（5 相似 / 2 冲突只标注）→ approve（写入 memory/facts/cli-实测条目.md）→ 再次 approve 409 退出码 1 → discard → list 空` 全链路符合口径。
- **文档**：README 新增「M15 摄入待审：前端待审区 + CLI + MCP ingest 工具」一节（前端/CLI/工具用法与三处一致的批准口径），MCP「写工具」一节补 `ingest_url` / `list_pending` 两行与计数（八件→十件）；落地页测试数同步为 263。

### M14 音视频段：yt-dlp 下载 + 本地 ASR 转录 + 降级三档

给摄入流水线接上音视频素材：`POST /ingest {url}` 遇到音视频链接自动走「yt-dlp 下载 → ffmpeg 抽音频 → 本地 faster-whisper 转录（带时间戳）→ 现有提炼/预检/待审」，抓不到就明确报错并保留 failed 任务、提示手动投喂。

#### 新增

- **音视频媒体流水线（`backend/media.py`）**：yt-dlp 锁 `2026.12.12` + faster-whisper 锁 `1.2.1` + `av` 锁 `16.1.0`，放进可选依赖组 `[project.optional-dependencies].media`（另附 `requirements-media.txt`），不污染核心依赖；未安装时明确报缺依赖并给安装命令。HTTP 响应为 `audio/*`/`video/*` 或 URL 命中媒体后缀/视频站点（douyin/youtube/bilibili/…）都路由到媒体链路，ffmpeg 抽 16kHz 单声道 WAV。
- **ASR 档位与时间戳**：本地 faster-whisper 默认 `large-v3`（官方 HF `Systran/faster-whisper-large-v3`，锁 revision `edaa852ec7e145841d8ffdb056a99866b5f0a478`），设备默认 `cpu` + `int8`（6GB 显存放不下大模型；`MEMLAYERS_ASR_DEVICE`/`MEMLAYERS_ASR_COMPUTE_TYPE`/`MEMLAYERS_ASR_MODEL`/`MEMLAYERS_ASR_LANGUAGE`/`MEMLAYERS_ASR_CPU_THREADS`/`MEMLAYERS_ASR_DOWNLOAD_ROOT` 可覆盖）；转录写 `transcript.txt`（`[mm:ss.s -> mm:ss.s] 文本`）与 `transcript.json`（全量 segments），只落 `.sandbox/ingest/media/<task_id>/`，不进源 vault；素材超 2 万字符截断进提炼。
- **任务状态如实（不假装实时）**：`execution` 仍为 `sync`；新增 `stages[]` 逐阶段 `name/status/duration_ms/detail`（download/audio_extract/transcribe/refine/precheck）、任务顶层 `duration_ms`、`media` 块（下载元数据/音频参数/ASR 实际档位与 `transcribe_s`、`speed_x_realtime`、段数、字数、产物相对路径）；`task_summary` 增加 `asr_model`/`segment_count`/`media_duration_s`/`duration_ms`/`error_stage`/`error_code`。
- **降级三档**：
  1. 自动抓取失败（反爬/登录态/链接失效/不支持/超时）→ 明确中文错误 + `code` + `hint`，`detail` 为对象带回 `task_id`/`stage`/`stages`；
  2. 手动投喂：新增 `POST /ingest {"media_file": "文件名"}`（`MEMLAYERS_INGEST_INBOX`，默认 `.sandbox/ingest/inbox/`，只收纯文件名 + 音视频后缀、拒绝路径穿越，跳过下载直接抽音频转写）；`text` 模式沿用；
  3. 失败留档：媒体链路失败落 `status=failed` 任务（`error.stage/code/message/hint` + 已执行阶段耗时），`GET /ingest?status=failed` 可查，不静默丢弃；`approve`/`discard` 对 failed 返回 `409`；不抓 cookie、不自动登录、不做反爬对抗。
- **安全**：媒体/转录产物只在 ingest 沙盒目录；`/ingest*` 鉴权口径不变（可选 Bearer）；错误详情脱敏 URL 查询串/签名与密钥。
- **测试**：新增 `tests/test_media.py` 16 例——媒体 URL 识别、`audio/*` 响应路由、全链替身跑通（阶段耗时/时间戳落盘/待审不落盘/approve 才写沙盒/源 vault 零改动）、LLM 提炼收到转录文本、下载失败/ASR 失败/缺依赖/空转录各自留 failed 任务与提示、`media_file` inbox 校验与路径穿越拒绝、时间戳与截断、ASR 参数透传、真实 ffmpeg 抽 16k 单声道（合成 wav fixture，无 ffmpeg 时跳过）、鉴权；更新 `tests/test_ingest.py` 音视频响应用例（转媒体链路留 failed 任务）；全量 **246** 个 pytest 用例通过，`ruff check .` 无告警。
- **真实收**：验收素材（维护者提供的抖音技术视频，235.0s 音频）链接直投被抖音 Cookie 墙拦下→`422 cookies_required` + failed 任务；素材音频走全链：yt-dlp 下载 0.9s、ffmpeg 0.3s、`large-v3` CPU `int8` 转写 227.7s（≈1.03× 实时，137 段 / 1363 字 / 语言置信度 0.9986）、refine 13.7s（本地 LLM 返回非 JSON 按既有口径摘录式降级）、预检 0.5s（4 相似 / 2 冲突只标注），候选进 `pending` 未落盘。素材与转录不进仓库。
- **文档**：README 新增「M14 音视频段」口径与实测、环境变量 8 项、接口一览同步；落地页测试数更新为 246。依赖踩坑：faster-whisper 1.2.1 调 `av.open(metadata_errors=...)`，PyAV 19 已移除该参数，`av` 锁 `16.1.0`。

### M13 摄入后端段1：任务模型 + 文本/网页摄入 + 提炼 + 预检 + 待审 API

为第三期内容摄入流水线补上"feed 上游"：先审后入、默认不落盘、去重冲突预检、抓取失败不静默。

#### 新增

- **摄入任务模型**（`backend/ingest.py` + `backend/app.py`）：`POST /ingest {url|text, title?}` 建任务（同步完成抓取/提炼/预检，`execution: "sync"` 预留 `async`）、`GET /ingest/{id}`、`GET /ingest?status=pending`、`POST /ingest/{id}/approve`（写锁内走现有 `run_feed(apply=True)` 落沙盒）、`POST /ingest/{id}/discard`。任务状态 `pending`/`approved`/`discarded`；任务与候选 JSON 存 `.sandbox/ingest/`（沙盒同级，`MEMLAYERS_INGEST_DIR` 可覆盖），不进 `sample-vault/` 原件；默认不自动落盘。
- **输入两档**：`text` 直接投喂；`url` 用标准库 `urllib` + `html.parser` 抓网页抽正文（无新依赖，优先 `<article>`/`<main>`、跳过脚本/导航/页脚、按 header→meta→utf-8→gb18030 解码；2MB / 2 万字符上限）。抓取失败返回明确中文错误 + 降级建议：非法协议/非 HTML/音视频（指向 M14）/过大/抽不到正文为 `400`/`422`，HTTP/网络失败为 `502`，不静默。
- **提炼**：LLM 复用现有 `MEMLAYERS_LLM_*` 环境变量与 `answer.chat_completion`，产出候选 `title`/`points`/`source`/`suggested_layer`/`content`（`mode=llm`）；未配置、调用失败、返回非法 JSON 时降级摘录式候选（标题 + 首段 + 来源链接，`mode=extractive`，`degrade_reason` 为 `no_llm_config`/`llm_error`/`llm_parse_error`），错误详情脱敏不回显密钥。
- **预检**：候选与现有库 hybrid 检索比对（索引按需增量刷新），标注 `similar`（已有相似条目路径 + 分数，阈值沿用 hybrid `0.054`）与 `conflicts`（同主题不同端口值，复用 dream v1 口径），只标注不拦截；索引/模型不可用时预检降级说明原因，不阻断建任务，approve 前建议人工核对。
- **安全**：`/ingest` 纳入可选 Bearer 鉴权前缀；approve 与 discard 持全局写锁（与 `/feed`、`/dream/apply` 同一把）；approve 未落盘（如 L0 满）返回 `409` 且任务保持 `pending`；非法/不存在任务 id 返回 `400`/`404`，非 `pending` 状态操作返回 `409`。
- **测试**：新增 `tests/test_ingest.py` 23 例——建任务/默认不落盘与源 vault 零改动、输入校验、提炼三态（LLM/非法 JSON/调用失败脱敏）、本地合成 HTML 抽正文与五类抓取失败、`similar`+`conflict` 预检标注与无相似/模型不可用降级、approve 落盘与状态机、discard、L0 满 409 保持 pending、写锁阻塞、鉴权与路由细节；全量 **230** 个 pytest 用例通过，`ruff check` 无告警。
- **文档**：README 新增「M13 摄入后端 curl 实测」一节与环境变量/接口一览/安全说明同步；落地页测试数更新为 230。

### M12 写工具：并发锁 + apply 前重检 + MCP 三件写工具默认关

为 MCP 开放写工具：写开关默认关闭、写路径共用一把进程内锁、dream apply 前重检，并开放三件写工具（`feed_memory` / `dream_preview` / `dream_apply`）。分两段落地，段2 收口 MCP `dream_apply` 与文档同步。只读五件行为未变。

#### 段1：开关、共享写锁、apply 前重检、feed_memory / dream_preview

- **写工具开关（默认关）**：`backend/mcp_server.py` 只在 `MEMLAYERS_MCP_WRITE=1` 时注册写工具（未设/`0`/`true` 等一律只读五件）；`create_server(write=?)` 工厂按开关构建，stdio 子进程同样读取该环境变量。README 新增「写工具（默认关闭）」一节，写明写入范围、判定口径与风险边界。
- **写工具两件**：`feed_memory(text, title=None, apply=True)` 薄封装 `app.run_feed`（与 `POST /feed` 逐字段一致，只写沙盒副本，`apply=false` 只判定，L0 满只给挤掉建议不写）；`dream_preview(ids=None)` 只读预览不改库，返回 `fingerprint`。
- **共享写锁**（`backend/write_lock.py`）：`WRITE_LOCK = threading.RLock()` + `write_lock()`，REST `/feed` 写、`/dream/apply`、`/dream/preview` 与 MCP 写工具共用同一把，`backend/app.py` 抽出 `run_feed` / `run_dream_preview` / `run_dream_apply` 供 REST 与 MCP 复用。
- **apply 前冲突重检**：`POST /dream/preview` 返回 `fingerprint`（覆盖冲突对、改写方案与受影响文件全文哈希）；`POST /dream/apply` 接受可选 `expected`，在写锁内重跑冲突检测后比对，预览后状态已变（冲突消失/新增/目标文件被改）返回 `409` 并说明当前冲突状态、不改写任何文件；省略 `expected` 按当前最新方案应用（兼容旧调用）。
- **测试**：新增 `tests/test_m12_write.py`（段1 20 例）：开关两种状态（含真实 stdio 子进程）、`feed_memory` 判定与 REST 一致性及 L0 追加、`dream_preview` 只读与指纹、`WRITE_LOCK` 互斥阻塞、重检 409 拒绝（冲突消失/新增）与命中应用。

#### 段2（收口）：MCP dream_apply 工具 + 文档同步

- **MCP `dream_apply(expected=None, ids=None)`**：仅开关开时注册（开关关五件 / 开三件写工具、合计八件），薄封装 `app.run_dream_apply`，与 REST `POST /dream/apply` 同锁同重检、返回逐字段一致，只写沙盒副本（源 vault 只读，`POST /sandbox/reset` 可恢复）。工具描述与 server instructions 写明：必须先 `dream_preview` 拿到 `fingerprint` 并以 `expected` 传入；预览后状态已变会被拒绝（REST 为 `409`）且零改写；省略 `expected` 仅保留兼容路径。参数错误与 REST 同口径（`ValueError` / `HTTPException` 转 `ToolError`）。
- **测试**：`tests/test_m12_write.py` 补段2 7 例——preview→apply 指纹命中正常改写（只写沙盒、源 vault 不变）、`expected` 不符拒绝零改写（冲突消失/新增两种）、省略 `expected` 兼容路径、与 REST 逐字段及落盘字节一致、持 `WRITE_LOCK` 期间阻塞、参数错误；开关与工具数断言同步为五件/八件、描述断言补 `dream_apply`；全量 **207** 个 pytest 用例通过，`ruff check` 无告警。
- **文档**：README「写工具」一节补 `dream_apply` 工具行与推荐流程（`dream_preview` → 核对 diff/`fingerprint` → `dream_apply(expected=指纹)`，失败重新预览）；同步「共八件」等计数；落地页测试数与写工具文案同步。


## v0.3.0 — 只读 MCP server（stdio，2027-01-01）

把前两期的检索、问答、四层概览、条目详情与保鲜报告包成一个只读 MCP server，走 stdio 挂进 Claude Code、Cursor 等 MCP 客户端，让外部 agent 直接查这座分层记忆库；语义（冲突以 `preferred` 为准、`low_confidence` 明确说不知道、`stale` 标注可能过期）原样穿透，不二次加工。

### 新增

- **只读 MCP server**（`backend/mcp_server.py`，官方 Python SDK `mcp==2.4.1`，stdio 传输）：五件只读工具 `search_memories` / `ask_memory` / `list_layers` / `get_memory` / `freshness_report`，直接薄封装现有后端函数（`run_search` / `run_ask` / `get_layers` / `get_memory` / `get_freshness`），返回字段与对应 REST 接口逐项一致，不复制业务逻辑。
- **stdio 入口**：`python -m backend.mcp_server`；协议消息只走 stdout，日志走 stderr（无启动横幅、无 `print`）；配置沿用 `MEMLAYERS_VAULT` / `MEMLAYERS_SANDBOX_DIR` / `MEMLAYERS_INDEX_PATH` / `MEMLAYERS_LLM_*` 环境变量，不新增配置文件，默认读 `sample-vault/`。
- **保鲜与冲突语义穿透**：server `instructions` 与各工具描述写明——冲突对双命中以 `preferred`（verified 较新者）为准；`low_confidence` 为真即库内无足够依据，必须明确回答不知道、不得编造；`stale` 来源标注可能过期；无索引时返回「先建索引」的明确错误而不是空结果。
- **版本号单一出处**：`backend/__init__.py` 的 `__version__` 同时供 FastAPI `version` 与 MCP server `version` 使用，`pyproject.toml` 同步为 `0.3.0`，由 `tests/test_version.py` 校验一致。
- **文档**：README 新增「MCP 接入（只读，stdio）」一节（工具一览表、口径、Claude Code / Cursor 配置示例、stdio 说明与真客户端验收记录）；落地页新增「只读 MCP 接入」卡片与版本号、测试数同步。
- **测试**：新增 `tests/test_mcp.py`（SDK in-memory `Client` 调五件工具，逐项比对 REST 字段、冲突 preferred、无依据拒答、无索引报错、导入无 stdout 输出，另含真实 stdio 子进程握手）与 `tests/test_version.py`；全量 **180** 个 pytest 用例通过，CI 跑 ruff + pytest。

### 真客户端验收（M11）

在维护者本机的 Antigravity 里按 README 的 stdio 配置挂载 `memlayers`（默认 `sample-vault/`，索引已建），由真客户端发起三题，全部符合口径：

| 题目 | 结果 |
|---|---|
| 冲突题「本地端口到底是 11434 还是 8080？」 | 回答以 `preferred` 条目为准，给出 **8080**，并标注被取代的旧条目 |
| 无依据题（问样本库没有的字段） | `low_confidence=true`，明确回答「不知道」，不编造 |
| `freshness_report` | 分布返回 fresh 7 / aging 2 / stale 2 / missing 1（样本库 12 条，按当天现算） |

### 已知限制（backlog）

- **只读**：写工具未开放，MCP 侧不能投喂、归并、重置沙盒（写入仍只走 REST `/feed`、`/dream/*`、`/sandbox/reset`）。
- **MCP resources 未做**：客户端只能调工具，看不到资源列表或订阅。
- **检索/问答依赖已建索引**：MCP 不提供建索引工具，仍需先用 `python -m backend.app` 调一次 `POST /index/rebuild`（或把 `MEMLAYERS_INDEX_PATH` 指向已有索引）。
- **dream 冲突检测 v1 只认端口**：自动检测冲突对目前仅识别端口取值冲突，未覆盖时间、名称、路径等其他类型。
- **`dream/apply` 无并发锁**：同一沙盒并发 apply 无互斥保护，适合单人本地演示。
- **摘录式降级不生成回答**：未配置 `MEMLAYERS_LLM_*` 或 LLM 调用失败时 `ask_memory` 只返回 top-k 片段与出处。
- **`httpx` 弃用警告待迁移**：测试仍报 Starlette TestClient 的 `httpx` 弃用警告，仅告警不影响用例。
- **第三期（内容摄入流水线）尚未开始**。

### 开发过程明细（M10–M11）

- **M10 段1**（`feat(m10)`）：`backend/mcp_server.py` 五件只读工具 + stdio 入口；`backend/app.py` 把 `run_search` / `run_ask` / `get_layers` / `get_memory` / `get_freshness` 抽成 MCP 与 REST 共用函数；`pyproject.toml` / `requirements.txt` 锁 `mcp==2.4.1`；`tests/test_mcp.py` 首次落地。
- **M10 段2**（`docs(m10)`）：README 新增「MCP 接入（只读，stdio）」整节（启动命令、环境变量、工具一览、口径、Claude Code / Cursor 配置、stdio 说明），落地页新增 MCP 卡片。
- **M11 真客户端验收**：Antigravity 以 stdio 挂载 `memlayers`，冲突题、无依据题、保鲜报告三题真调全过（结果见上表）；无代码改动，验收结论写入 README MCP 一节。

## v0.2.0 — 第二期 · 本地 RAG 问答（2027-01-01）

第二期把记忆层接上检索与问答：在沙盒 vault 上做切分与向量索引，提供混合检索（BM25 + 向量 RRF 融合）与保鲜感知降权、冲突标注、无依据拒答，并落地 `/ask` 问答接口与前端问答区，全部离线可跑。

### 新增

- **切分与索引**（`backend/chunker.py`、`backend/indexer.py`）：按标题前缀切 chunk，单文件 SQLite 索引（fastembed ONNX CPU bge-small-zh-v1.5 512 维 + sqlite-vec），`POST /index/rebuild` 按文件 sha256 增量重建，模型/维度/schema 不一致自动全量重建。
- **混合检索**（`backend/search.py`）：`GET /search?q=&k=&mode=hybrid|vector|keyword`；RRF k=30 融合，保鲜降权 fresh 1.0 / aging 0.9 / stale 0.85 / missing 1.0（缺 verified 标注）；冲突对双命中标 `conflict_group` 与 `preferred`。
- **无依据拒答**：top-1 分数/距离阈值（hybrid 0.054 / keyword 0.027 / vector 距离 0.558）**OR** 查询覆盖率（top-k 与全库正文覆盖率均 < 0.65），响应回显 `query_coverage` / `library_coverage` / `uncovered_chars` 与阈值。
- **`POST /ask` 问答**（`backend/answer.py`）：内部走 hybrid 检索；LLM 接入走 `MEMLAYERS_LLM_BASE_URL` / `MEMLAYERS_LLM_MODEL` / `MEMLAYERS_LLM_API_KEY` / `MEMLAYERS_LLM_TIMEOUT` 环境变量（OpenAI 兼容 `/v1/chat/completions`），未配置或调用失败时摘录式降级；冲突必须指出并以 preferred 为准，`low_confidence` 确定性拒答，`stale` 来源标注可能过期。
- **前端问答区**（`frontend/index.html`）：三题示例、mode 徽标与降级原因、冲突提示、引用出处列表（可点路径展开条目）、「重建索引」按钮，沿用液态玻璃样式与 401 鉴权弹窗。
- **评估集与日志**（`eval/eval-set.json` v1.0，30 题；`eval/run_eval.py`、`eval/sweep_m7.py`、`docs/eval-log.md`）：支持题 25 + 无依据题 5，三模式跑分与参数扫描全表可复现。
- **测试**：166 个 pytest 用例（切分索引、检索、阈值校准、覆盖率拒答、`/ask`、前端问答区），CI 跑 ruff + pytest。

### 评估结果（评估集 v1.0，30 题，基准日 2026-12-31）

配置：RRF k=30 / stale 0.85 / coverage_min 0.65 / bge-small-zh-v1.5 512 维 / 13 chunk。命令 `python eval/run_eval.py --date 2026-12-31 --json eval/results/m8-precal-rescaled.json`，全表见 `docs/eval-log.md`。

| 模式 | Recall@5 | 引用正确率 | 冲突处理正确率 | 无依据拒答率 | p50 延迟(ms) |
|---|---|---|---|---|---|
| hybrid | 0.94 | 0.92 | 1.0 | 1.0 | 7.78 |
| keyword | 0.92 | 0.88 | 1.0 | 1.0 | 2.34 |
| vector | 0.92 | 0.88 | 1.0 | 1.0 | 7.11 |

25 道支持题 0 误拒；未全命中题号为排序问题（hybrid F12/X19、keyword F12/X13/X19、vector F12/X14/X19）。

### 已知限制（backlog）

- **F12/X19 漏召回属预期语义**：`archive/old-port-note.md` 在 keyword/vector 两路均排第 1，但 `verified` 超 90 天判 stale 乘 0.85 后低于两路第 2 的新鲜条目；取消降权（stale=1.0）会让冲突正确率掉到 0.8，故按过期降权设计保留为已知未命中，不算 bug。
- **dream 冲突检测 v1 只认端口**：自动检测冲突对目前仅识别端口取值冲突，未覆盖时间、名称、路径等其他类型。
- **`dream/apply` 无并发锁**：同一沙盒并发 apply 无互斥保护，适合单人本地演示。
- **摘录式降级不生成回答**：未配置 `MEMLAYERS_LLM_*` 或 LLM 调用失败时只返回 top-k 片段与出处。
- **`httpx` 弃用警告待迁移**：测试仍报 Starlette TestClient 的 `httpx` 弃用警告，仅告警不影响用例。
- **第三期（内容摄入流水线）尚未开始**。

### 开发过程明细（M6–M8）

### M8 段2：前端问答区 + 第二期使用说明（收官段）

- **前端问答区**（`frontend/index.html`，沿用 M4 液态玻璃样式与现有 CSS token，无构建、无外链 CDN）：输入问题或三题示例（冲突 / 流程 / 无依据）→ 回车或「提问」调 `POST /ask`（`{"q", "k": 5}`）；结果区展示回答正文、`mode` 徽标（`llm 生成` / `extractive 摘录式`）与降级原因、冲突提示块（冲突组 + preferred + 被取代）、引用出处列表（编号 `[n]`、标题链、可点路径展开条目详情、`layer` 徽标、保鲜档位点、`verified`、`stale` 的「可能过期」标记、冲突 preferred/被取代标记）、`low_confidence` 的红色「不知道」态（含 `low_confidence_reason`）；「重建索引」按钮调 `POST /index/rebuild` 回报 chunk 与模型信息；鉴权沿用既有 `authFetch` 401 弹窗逻辑。
- **文档**：README 补充第二期使用说明（`/index/rebuild`、`/search`、`/ask`、`MEMLAYERS_LLM_*` 占位符示例、前端问答区、评估结果表 hybrid Recall@5 0.94 / 冲突 1.0 / 拒答 1.0）；修正检索口径段的过期参数（RRF k=30、stale 0.85、阈值 0.054/0.027/0.558 与 M7/M8 前置一致）；新增问答区桌面与 390px 截图（`docs/assets/ask.png`、`docs/assets/ask-mobile.png`）。
- **测试**：`tests/test_frontend.py` 新增问答区锚点与接线断言（含引用字段、冲突 preferred、不知道态、mode 徽标、重建索引按钮、路径点击展开详情），pytest 全过、ruff 干净。
- **实测**：本地起服务三题真跑（端口冲突 → 冲突提示 + 5 条引用 + `mode=extractive`；整理流程 → 5 条引用无冲突；无依据 → `low_confidence=true`、`refused=true` 拒答）；另用本地 llama.cpp 0.5B（端口 8080，`MEMLAYERS_LLM_*` 指向它）验证 `mode=llm` 分支真实返回；390px 视口 `scrollWidth == clientWidth` 无溢出。后端接口契约、检索参数、评估集与 `sample-vault/` 均未改动。

### M8 段1：问答后端 `/ask`（LLM 抽象 + 摘录式降级）

- **新增 `POST /ask`**（`backend/answer.py` + `backend/app.py`）：请求 `{"q", "k"}`（`k` 1-20，默认 5），内部固定走 M6 hybrid 检索（检索参数与评估集未动），返回 `answer` / `citations[]`（编号 `n` 与回答引用 `[n]` 对应，带 `path`/`title_chain`/`layer`/`verified`/`freshness`/`stale`/`snippet`/冲突字段）/ `conflict`（`detected`/`count`/`groups`/`message`）/ `low_confidence` / `mode`（`llm` / `extractive`），另回显 `refused`/`degraded`/`degrade_reason`/`degrade_detail`。
- **LLM 接入走环境变量抽象**：`MEMLAYERS_LLM_BASE_URL` / `MEMLAYERS_LLM_MODEL` / `MEMLAYERS_LLM_API_KEY`（可选）/ `MEMLAYERS_LLM_TIMEOUT`（可选，默认 60s），OpenAI 兼容 `/v1/chat/completions`（支持裸地址、`.../v1`、`.../v1/chat/completions` 三种写法）。BASE_URL 或 MODEL 缺任一项视为未配置；未配置或调用失败（超时/非 200/缺字段/空回答）时摘录式降级（top-k 片段 + 出处，不生成），接口仍 200、错误详情截断且不回显密钥。
- **回答口径**（prompt 与降级文案同时落实）：只依据检索片段并带引用编号；冲突对命中必须指出冲突并以 `preferred`（verified 较新）为准；`low_confidence` 时确定性拒答「不知道」并列出最接近出处（不调用 LLM，不自由发挥补齐）；`stale` 来源在回答与引用里标注可能过期（`citations[].stale`）。
- **鉴权与沙盒**：`/ask` 纳入可选 Bearer token 保护（`/ask` 前缀）；索引仍在沙盒目录，`sample-vault/` 原件未动（测试校验哈希）。
- **文档**：README 新增 M8 `/ask` 说明与环境变量表；新增 `.env.example`（全占位符）。
- **测试**：新增 `tests/test_ask.py`（摘录降级、冲突提示与 preferred、无依据拒答不调 LLM、stale 标注、mock LLM 引用齐全与 prompt 口径、LLM 失败/空回答/密钥回显降级、HTTP 客户端请求形状、鉴权/参数校验/无索引 400），pytest 全过、ruff 干净。

### M8 前置：low_confidence 分数阈值按 k=30 重校

- **阈值重校**（`backend/search.py`）：RRF k=60 → 30 后融合分尺度约翻倍，按 k=30 / stale 0.85 重新校准分数兜底：`hybrid_min_score` 0.022 → **0.054**（支持题 top-1 最低 0.054839，F04）、`keyword_min_score` 0.011 → **0.027**（支持题最低 0.027419，F04）；`vector_max_distance` 不经过 RRF，复核维持 **0.558**。取法沿用 M6「支持题零误拒」上界下方。覆盖率口径 `COVERAGE_MIN=0.65` 不动。
- **评估（公开集 30 题，三模式重跑）**：hybrid Recall@5 0.94 / 引用 0.92 / 冲突 1.0 / 拒答 1.0、keyword 0.92 / 0.88 / 1.0 / 1.0、vector 0.92 / 0.88 / 1.0 / 1.0，与 M7 段2 逐项一致；25 道支持题 0 误拒；hybrid N27 由覆盖率改由 `top1_below_threshold` 拦截（分数兜底重新生效）。分布边界与依据见 `docs/eval-log.md`。
- **测试**：新增阈值重校断言用例；pytest 全过、ruff 干净。

### M7 段2：检索参数调优 + 漏召回分析（收官段）

- **默认参数调整**（`backend/search.py`）：RRF `k` 60 → **30**；保鲜降权 stale 系数 0.7 → **0.85**（fresh 1.0 / aging 0.9 / missing 1.0 不变）。依据：12 组参数网格（stale 0.5/0.7/0.85/1.0 × RRF k 30/60/100，每组重跑 30 题三模式）里 hybrid Recall@5 0.94 / 引用正确率 0.92 并列第一且冲突/拒答均 1.0；该组合把 vector 路 Recall@5 0.82 → 0.92、引用正确率 0.76 → 0.88（hybrid/keyword 零回退）。stale=1.0 因冲突正确率掉到 0.8 被淘汰。全表见 `docs/eval-log.md`，扫描脚本 `eval/sweep_m7.py`。
- **漏召回根因（F12/X19，`archive/old-port-note.md`）**：非切分、非层权重、非措辞问题——archive chunk 在 keyword 与 vector 两路均排第 1，但 `verified` 超 90 天判 stale 乘 0.7 后（0.022951）低于 RRF k=60 两路第 2 的 fresh chunk（0.032258，名次分差仅 1.6%）。属过期记录按设计降权的预期语义，如实标注为已知未命中，未硬凑。
- **评估（公开集 30 题，三模式重跑）**：hybrid Recall@5 0.94 / 引用 0.92 / 冲突 1.0 / 拒答 1.0（与段1 持平）；keyword 0.92 / 0.88 / 1.0 / 1.0（持平）；vector 0.92 / 0.88 / 1.0 / 1.0（段1 为 0.82 / 0.76 / 1.0 / 1.0）；25 道支持题 0 误拒。未命中：keyword F12/X13/X19、hybrid F12/X19、vector F12/X14/X19。
- **测试**：同步默认参数断言（stale 0.85）与 low_confidence reason 允许值（含 `coverage_below_threshold`）；pytest 全过、ruff 干净。

### M7 段1：无依据拒答改进（查询覆盖率第二道判定）

- **`/search` 新增覆盖率判定**：`low_confidence` 在原有 top-1 分数/距离阈值之外，增加查询内容字符覆盖率判定（OR 关系，任一触发即拒答）。查询内容字符在返回 top-k 正文与索引全库正文的覆盖率都低于 `COVERAGE_MIN=0.65` 时判 `coverage_below_threshold`，拦「实体命中（库内人物）但所问属性不在库内（银行卡号/生日/手机号）」的无依据题。
- **新增响应字段**：`query_coverage`（top-k 正文覆盖率）、`library_coverage`（全库正文覆盖率）、`uncovered_chars`（未覆盖内容字符）；`low_confidence_thresholds` 增加 `coverage_min`。
- **评估（公开集 30 题，三模式重跑）**：无依据拒答率 keyword 0.2→1.0、hybrid 0.2→1.0、vector 0.4→1.0；Recall@5（0.92/0.94/0.82）、引用正确率（0.88/0.92/0.76）、冲突正确率（1.0）与 M6 基线逐项一致，25 道支持题 0 误拒。分布与阈值依据见 `docs/eval-log.md`。
- **测试**：新增覆盖率判定用例（实体命中属性缺失判拒、正常支持题不误拒、no_hits 回显、阈值回显），pytest 全过、ruff 干净。

### M6 段2：检索接口（`/index/rebuild` + `/search`）

- **`POST /index/rebuild`**：对沙盒库切分 + 向量化，返回 chunk 数、耗时、模型名、维度、增量跳过数（另有 `rebuilt_chunks` / `rebuilt_files` / `removed_files` / `changed_paths` / `removed_paths` / `index_bytes` / `full_rebuild`）。增量按文件 sha256 只重算变更/新增篇并清理已删除篇；模型/维度/schema 不一致自动全量重建。
- **`GET /search?q=&k=&mode=hybrid|vector|keyword`**：返回 chunk 列表（路径、标题链、片段、layer、verified、freshness 现算、`vector_rank`/`keyword_rank`、`rrf_score`/`score`、`conflict_group`/`preferred`）与 `low_confidence`。融合 RRF `k=60`；保鲜降权 fresh `1.0` / aging `0.9` / stale `0.7` / missing `1.0`（标 `verified_missing`）；冲突对双命中时两条都保留并标注 preferred；`low_confidence` 阈值初值待 M7 评估集校准（响应 `low_confidence_thresholds` 明示）。
- **鉴权与沙盒**：两个新接口纳入可选 Bearer token 保护（`/index`、`/search` 前缀）；索引写只落沙盒目录（默认 `.sandbox/index.sqlite`），不动 `sample-vault/` 原件。

### 安全修复

- **API 访问令牌（可选）**：设置环境变量 `MEMLAYERS_TOKEN` 后，所有 API 路由（`/layers`、`/memories`、`/freshness`、`/feed`、`/dream/*`、`/sandbox*`）要求 `Authorization: Bearer <token>`，缺失/错误返回 `401`；静态页面与 `GET /health` 豁免。前端从 `localStorage` 读 token 并在 401 时弹窗填入，页面可直接打开。未设 token 时行为与之前完全一致（loopback 本地演示）。
- **非 loopback 启动闸门**：`MEMLAYERS_HOST` 不是 `127.0.0.1` / `localhost` / `::1` 且未设 `MEMLAYERS_TOKEN` 时，`python -m backend.app` 打印明确错误并以退出码 2 拒绝启动。
- **测试**：新增 `tests/test_auth.py`（88 个用例全过），覆盖无头 401、对头 200、错头/畸形头 401、`/health` 与静态页豁免、启动闸门函数与 CLI 拒绝启动。
- **文档**：README 新增「安全说明」（鉴权、启动闸门、token 使用与生成建议）。
- **提交元数据清理**：重写 Git 历史，把 9 个 commit 的 author/committer 个人邮箱统一替换为 `muotisi661@users.noreply.github.com`（作者名、commit message、文件内容均不变，`HEAD` tree 不变）；tag `v0.1.0` 重打并 force push，Release 同步重建。

## v0.1.0 — 第一期 · 记忆层可视化

第一期把「分层记忆治理」跑通成一个可本地运行、可交互演示的完整系统：一套四层记忆模型、一个只读的样本 vault、一组带沙盒隔离的后端接口、一个无构建的液态玻璃可视化前端。

### 新增

- **四层记忆模型**：L0 KERNEL（每次启动必读的核心事实，带字符上限与 KERNEL / user 双配额）、L1 VAULT（按主题分目录的结构化长期记忆）、L2 INDEX（索引与摘要）、L3 ARCHIVE（归档，不删除）。每条记忆带 `verified` 日期，保鲜档位（新鲜/临期/过期/缺 verified）用时现算、不落盘存状态。
- **数据层解析**：解析 vault 为统一的 `MemoryEntry` 模型（id / title / tags / verified / freshness / content / path / warnings），附 12 条虚构样本的 `sample-vault/` 作为演示数据。
- **后端八接口与沙盒隔离**：`GET /health`、`GET /layers`、`GET /memories`、`GET /memories/{id}`、`GET /freshness?at=`、`POST /feed`、`POST /dream/preview`、`POST /dream/apply`，另有 `GET /sandbox`、`POST /sandbox/reset` 两个沙盒管理接口。所有读写都落在沙盒副本（`.sandbox/vault`），样本源 `sample-vault/` 永不被改写。
- **投喂判定（规则引擎 v1）**：按「易腐值 → 约束/偏好（L0 候选，满时只给挤掉建议）→ 流程/步骤 → 长文/资料 → 一句话事实 → 判不了进 inbox」的顺序给出层级与理由；先判定、`apply=true` 才写入沙盒。
- **dream 归并**：`/dream/preview` 输出旧句→新句改写 diff（不落盘），`/dream/apply` 把改写写入沙盒并返回回执；改写口径是改写原句不留补丁，同时把目标条目 `verified` 更新为两者较新日期；`/sandbox/reset` 一键恢复样本原件。
- **液态玻璃可视化**：单页、无构建、无外部 CDN，离线可开。包含 hero 记忆总量、四层玻璃板与 L0 双配额条、保鲜时间轴滑杆（-30 ~ +180 天，四档计数随基准日现算）、按层筛选、投喂判定闭环（判定 → 写入沙盒 → 重置沙盒）、dream 归并 diff 演示；390px 移动端单列不溢出，键盘焦点可见，尊重 `prefers-reduced-motion`。
- **测试与 CI**：74 个 pytest 用例（解析、接口、沙盒、投喂、dream、前端锚点、冒烟），CI 跑 ruff + pytest。
- **文档**：README 快速开始、接口一览与页面截图；`docs/` 下有数据层、后端 API、可视化前端三份设计文档，以及项目主页落地页 `docs/index.html`。

### 快速开始

与 README「快速启动」一致：

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows；Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# 一条命令启动（默认 127.0.0.1:8000，可用 MEMLAYERS_HOST / MEMLAYERS_PORT 覆盖）
python -m backend.app
# 等价写法：uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

启动后打开 `http://127.0.0.1:8000` 即见可视化前端；`http://127.0.0.1:8000/docs` 看 OpenAPI；`GET /health` 是连通性探针。

跑测试：

```bash
python -m pytest -q
```

### 已知限制

- **dream 冲突检测 v1 只认端口**：自动检测冲突对目前仅识别端口取值冲突，未覆盖其他类型的冲突（时间、名称、路径等）。
- **`dream/apply` 无并发锁**：同一沙盒同时被多次 apply 时没有互斥保护，适合单人本地演示，不适合并发调用。
- **`httpx` 弃用警告待迁移**：测试运行时 Starlette 的 TestClient 报 `httpx` 弃用警告（建议迁 `httpx2`），尚未迁移，仅告警不影响用例结果。
- 第二期（本地 RAG 问答）与第三期（内容摄入流水线）尚未开始，见 README 路线图。

### 许可

MIT
