# MemLayers

**带分层记忆治理的个人 AI Agent 系统，本地模型驱动，开源。**

A personal AI agent system with layered memory governance — local-model driven, open source.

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

- **第一期 · 记忆层可视化**（进行中）：四层流转、保鲜衰减时间轴、dream 归并 diff、投喂判定交互
- **第二期 · 本地 RAG 问答**：混合检索 + 本地模型回答 + 强制引用溯源，带自建评估集
- **第三期 · 内容摄入流水线**：视频转录/网页文章自动提炼入库，去重与冲突检测

## 与 agent-memory-kit 的关系

[agent-memory-kit](https://github.com/muotisi661/agent-memory-kit) 是记忆治理的「库」（规则 + `amk.py` 工具），
MemLayers 是它之上的「应用」：把同一套治理理念做成可交互、可演示的完整系统。两个仓库互相导流。

## 快速启动

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows；Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# 一条命令启动（默认 127.0.0.1:8000，可用 MEMLAYERS_HOST / MEMLAYERS_PORT 覆盖）
python -m backend.app
# 等价写法：uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

启动后打开 `http://127.0.0.1:8000/docs` 看 OpenAPI；`GET /health` 是连通性探针。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MEMLAYERS_VAULT` | `sample-vault/` | 源 vault（只读原件，任何写接口都不碰） |
| `MEMLAYERS_SANDBOX_DIR` | `.sandbox/vault/` | 沙盒副本目录（已 `.gitignore`） |
| `MEMLAYERS_HOST` / `MEMLAYERS_PORT` | `127.0.0.1` / `8000` | 监听地址 |

### 沙盒与读写口径

- 启动时把源 vault 复制到沙盒目录；**所有只读接口（`/layers`、`/memories`、`/memories/{id}`、`/freshness`）统一读沙盒**，写接口只写沙盒，样本源 `sample-vault/` 永不被改写。
- `POST /sandbox/reset` 一键清空沙盒并从源重新复制，reset 后沙盒即样本原件；`GET /sandbox` 看沙盒状态。
- `POST /feed` 投喂判定（规则引擎 v1）：返回判定层级 + 理由 + 目标路径建议；`apply=true` 才写入沙盒。规则顺序：易腐值 → 约束/偏好（L0 候选，满时只给挤掉建议不自动挤）→ 流程/步骤 → 长文/资料 → 一句话事实 → 判不了进 inbox。
- `POST /dream/preview` 归并预览：输入两条冲突条目 id（`{"ids": ["kernel/KERNEL.md", "memory/facts/local-model-port.md"]}`），省略 `ids` 则自动检测样本库冲突对；返回旧句→新句改写 diff 与受影响文件，**不落盘**。改写口径是改写原句不留补丁（旧端口值整句更新，去掉「旧记录/待归并」类括号注释），并把目标条目的 `verified` 更新为两者较新日期。
- `POST /dream/apply` 应用归并：把预览改写写入沙盒副本，返回回执（`changed_files`、改后片段 `after_snippet`）；`POST /sandbox/reset` 一键恢复样本原件。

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
| `POST /feed` | 投喂判定（规则引擎 v1，可选写入沙盒） |
| `POST /dream/preview` | 归并预览（冲突改写 diff，不落盘） |
| `POST /dream/apply` | 应用归并到沙盒副本（返回回执） |
| `GET /sandbox` | 沙盒状态 |
| `POST /sandbox/reset` | 清空沙盒并从源重新复制 |

## License

MIT
