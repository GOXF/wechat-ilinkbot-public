# Hark MCP（Cloudflare Worker 版）

Hark 的首选对接方式：不用自有服务器、不用临时链接，部署到 Cloudflare Workers
免费托管，固定 workers.dev 地址长效不变。Hark 只有 URL 输入框，所以密钥放
URL 路径里。

## 结构

- `worker.js`：单文件 Worker。`POST /mcp/<HARK_MCP_SECRET>` 是 MCP Streamable
HTTP（JSON-RPC 2.0：initialize / notifications/initialized / ping /
tools/list / tools/call），工具三个：`hark_claim_tasks`（领任务，processing
带 600 秒租约，超时回 pending）、`hark_submit_reply`、`hark_heartbeat`。
- 内部 API 给 Muse 分发层用，请求头 `X-Internal-Secret` 鉴权（与 URL 密钥
不同）：`POST /internal/enqueue`（client_key 幂等去重）、
`GET /internal/replies`（取 done 回复并标记 delivered，只取一次）、
`GET /internal/status`。
- 队列存 KV（绑定名 `HARK_QUEUE`），状态机 pending → processing → done →
delivered。错误密钥一律 404。
- 本地版同协议实现见 `../hark_mcp/server.py`。

## 绑定

- KV namespace → `HARK_QUEUE`
- secret_text → `HARK_MCP_SECRET`、`HARK_INTERNAL_SECRET`（两个不同的长随机串，
只存 Worker 绑定与本地 `data/hark-secrets.json`，不进仓库）

## Hark 里填

```
https://wechat-ilinkbot-hark.<workers.dev 子域>.workers.dev/mcp/<HARK_MCP_SECRET>
```

微信里喊 Hark 的任务由 Muse 分发层入队，Hark 调 MCP 工具领任务、交回复，
Muse 带前缀发回微信。
