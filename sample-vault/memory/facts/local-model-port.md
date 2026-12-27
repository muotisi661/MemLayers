---
tags: [fact, local-model]
verified: 2026-12-25
---

# 本地模型服务端口

2026-12 起本地模型服务改走 8080 端口（llama.cpp server），旧的 11434 已停用。
查法：`curl http://localhost:8080/health`。
