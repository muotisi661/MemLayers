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
- **段 3**：沙盒副本机制 + `/sandbox/reset` + `POST /feed` 规则引擎与 fixture。
- **段 4**：`POST /dream/preview` + `/dream/apply`（端口冲突对样本做验收），README 补启动与接口说明，CI 绿收口。

每段验收口径：pytest 全过 + curl 输出 + commit hash；公开文档先扫真名/路径/账号再推。
