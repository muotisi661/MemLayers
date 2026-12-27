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

> 第一期开发中，启动方式随 M3（后端 API）落地后补齐。

## License

MIT
