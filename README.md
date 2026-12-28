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
uvicorn backend.app:app --port 8000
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

### 接口一览

`GET /layers`、`GET /memories?layer=L1`、`GET /memories/{id}`、`GET /freshness?at=YYYY-MM-DD`、`POST /feed`、`GET /sandbox`、`POST /sandbox/reset`、`GET /health`。

## License

MIT
