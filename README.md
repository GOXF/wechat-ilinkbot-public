# wechat-ilinkbot

微信 iLink 多智能体桥：服务器主动推送，Muse / Hark 做大脑，微信只收发消息。

## 快速开始（给人看的）

新手从零开始（没有 MCP 链接、没有 Cloudflare 账号、没有服务器）看 [docs/from-scratch.md](docs/from-scratch.md)：分有 Muse、只接 Hark、手动三种场景，每步标明谁做、要注册什么、产物是什么。

有 Muse 的不用自己敲命令，三步：

1. **把仓库发给你的 Muse**（或其他能执行命令、能建 hook 的 agent），说一句话：

   > 帮我用 wechat-ilinkbot 把微信接入你：https://github.com/GOXF/wechat-ilinkbot-public

   仓库地址换成你拿到的那个。agent 会读仓库根目录的 [AGENTS.md](AGENTS.md) 自己完成克隆源桥、装依赖、接 hook。
2. **扫码**：agent 会发你一个二维码，用微信扫并确认——这是唯一要你本人做的事。
3. **发首条绑定**：扫码后 agent 开绑定窗口，10 分钟内给机器人发任意一条微信，你就成为 owner。之后发「Muse，你好」验收。

纯聊天型 agent（豆包等没有执行环境/hook 的）搭不了这个桥；Hark 是分发后的后端，不是桥的宿主。想手动搭，看 [docs/setup-checklist.md](docs/setup-checklist.md) 和 [docs/muse-hook-deployment.md](docs/muse-hook-deployment.md)，分发规则见 [docs/dispatch-spec.md](docs/dispatch-spec.md)。

基于腾讯官方 iLink 协议（扫码登录、长轮询收消息、主动推送），不使用插件控制电脑微信。源桥参考 gfydfhcf/wechat-ilink-muse-bridge；本项目在其 daemon 层之上加多后端分发，不改 ilink.py、不加第二个 poller。

## 架构

服务器事件 -> 分发层 -> Muse / Hark adapter（可并发）-> 统一发送队列（串行）-> 微信

- 单 poll / 单 daemon，驱动锁二选一，禁止双驱动抢同一微信号
- 回复带【Muse】/【Hark】前缀，系统推送带【系统】
- 微信 token 过期时转推自建 ntfy 告警，避免静默掉线
- 主动推送不更新会话粘性

## 三层分发（已定）

1. 昵称优先：消息开头显式点名 Muse / Hark；“你们都”并发分发两边
2. 引用次之：按被引 message_id 查出站登记表判定发送者（入站引用可还原，出站不能带引用）
3. 上一条粘性兜底：未过期时接上次后端；再不行默认 Muse

详见 docs/dispatch-spec.md，搭建顺序见 docs/setup-checklist.md。

## 安全边界

- data/session.json 等同登录密码，永不入库、永不分享
- 只回白名单主人；新发信人只能在主聊天批准，不在微信对话里批
- 密钥只进密码库，仓库里只放结构与占位符
- Hark 未补账号前只留 stub，明确回复待补账号，不由 Muse 冒充

## 管理界面（一期·只读）

Python 标准库实现，零依赖，默认只绑 127.0.0.1:18765：

```bash
python3 admin/app.py            # 打开 http://127.0.0.1:18765/
python3 admin/app.py --port 18766 --data-dir ~/workspace/projects/wechat-ilinkbot/data
```

总览桥健康/队列/今日发送、微信绑定（脱敏）、后端状态、发送记录、hook 日志尾部；每 15 秒自动刷新。永不展示 session token、context_token 与完整 owner id。设计见 docs/admin-ui.md。

## Hark 对接（首选：Cloudflare Workers 托管 MCP）

**首选方式（2026-12-11 定）**：不用自有服务器、不用临时链接。Hark MCP 服务部署到 Cloudflare Workers 免费托管，固定 `workers.dev` 地址长效不变；Hark 只有 URL 输入框、不能填 token/请求头，所以密钥放 URL 路径。流程：微信喊 Hark → 分发层把任务入队 → Hark 调 MCP 工具领任务、交回复 → Muse 带【Hark】发回微信。

在 Hark 的 MCP 设置里填（占位符换成真实子域与 secret）：

```
https://wechat-ilinkbot.<你的子域>.workers.dev/mcp/<HARK_MCP_SECRET>
```

Workers 版实现说明：

- 队列用 D1（或 KV）：任务状态 pending/processing/done/delivered，领任务带租约、超时自动回 pending，入队 `client_key` 幂等去重，与本地版 `hark_mcp/server.py` 语义一致
- secret 走 Workers 环境变量（`wrangler secret put`）：`HARK_MCP_SECRET`（URL 路径鉴权）与 `HARK_INTERNAL_SECRET`（内部 API 鉴权，两者必须不同），只进密码库/Workers secret，永不入库
- 工具三个：`hark_claim_tasks`（领待办，带租约）、`hark_submit_reply`（交回复）、`hark_heartbeat`（报活，返回待办数）；secret 错误的 MCP 请求一律 404
- 内部 API 给 Muse 分发层用，请求头 `X-Internal-Secret: <HARK_INTERNAL_SECRET>`：`POST /internal/enqueue`、`GET /internal/replies`（取回复并标记已取）、`GET /internal/status`
- 不需要自有域名，`workers.dev` 子域免费固定；以后绑自有域名也可，Hark 里改一次 URL 即可

生成两个不同的 secret（只进密码库/Workers secret，永不入库）：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # 跑两次，分别作两个 secret
```

备选方式（仅首选不可用时）：

- 自有服务器挂载：本地版 `hark_mcp/server.py`（标准库零依赖，SQLite 队列，默认 127.0.0.1:18766，`HARK_MCP_HOST/HARK_MCP_PORT/HARK_MCP_DB` 可配）挂到自有服务器反向代理后，URL 格式 `https://<域名>/mcp/<HARK_MCP_SECRET>`
- 邮箱桥：任务发 Hark 连的邮箱、回复走邮件回 Muse，分钟级延迟
- 网页队列：Hark 定时查看任务页并回写，轮询延迟

临时链接（quick tunnel 等地址会变的）不采用：地址一变 Hark 就断联。

## 状态

设计已定，实施中：先搭 Muse 侧与分发层，Hark 侧搭到只剩补账号。
