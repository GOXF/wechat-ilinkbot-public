# 三层回复分发规格

## 原则

- 仅新增分发层，不修改 ilink.py，不新增第二个 poller
- 单 poll / 单 daemon；Muse 与 Hark adapter 并发处理，发送统一串行
- 入站引用可用于路由；出站不能带引用，回复为普通消息加后端前缀
- Hark 未补账号前 stub 回复“待补账号”，不得由 Muse 冒充

## 落点

第一阶段在现有 daemon handler 前插入 Dispatcher，复用白名单、数据目录、驱动锁与发送逻辑。后续抽成中立 dispatcher 统一认领 pending 批次；不得把分发塞进 Muse hook 作为唯一入口，以免 Muse 离线时 Hark 也停摆。

## 数据结构（SQLite，WAL）

- outbound_messages：client_id 主键、message_id、owner_id、backend（muse/hark/system）、origin、prefix、text_hash、send_status、created_at/expires_at；保留 30 天或 10000 条
- sticky_state：owner_id 主键、last_backend、updated_at、expires_at、source；只在昵称/引用成功路由后更新，系统与主动推送不更新
- processed_batches：batch_key、owner_id、message_ids_hash、status、claimed_at、completed_at；防重投与重复回复
- 昵称别名表：Muse / Hark 本名起步，别名另行确认；fanout 表达含“你们都”

## 路由顺序

昵称（开头显式点名，剥离称呼后交后端；正文中间提及不触发）
-> 引用登记表（被引 message_id 查 outbound_messages）
-> 引用前缀兜底（引用原文以【Muse】/【Hark】开头）
-> 未过期粘性
-> 默认 Muse

冲突时最新显式昵称胜；引用无标记/缓存外不猜，继续粘性或默认。连发先逐条路由再合并，点名不同拆段并发，各段独立 trace_id、共用 batch_key 防重。

## 并发、队列与幂等

- 两后端并发、各自超时，互不等待；失败由 dispatcher 带该后端前缀报错，不切换冒充
- 单一串行发送队列，多气泡同组原子排队；优先级：系统告警 > 交互回复 > 普通主动推送
- 每个气泡带后端前缀；发送幂等键由 batch_key + backend + segment_index 确定性生成，重试复用
- 入站先认领再调后端；发送结果不确定先查台帐，不直接重发

## Hark 后端连接（首选：Cloudflare Workers 托管 MCP）

分发到 Hark 的段落经队列交 Hark 处理，首选对接方式（2026-12-11 定）：不用自有服务器、不用临时链接，Hark MCP 服务部署到 Cloudflare Workers 免费托管，固定 workers.dev 地址；Hark 只有 URL 输入框、不能填 token/请求头，密钥放 URL 路径：`https://wechat-ilinkbot.<子域>.workers.dev/mcp/<HARK_MCP_SECRET>`（占位符）。微信喊 Hark 任务入队（D1/KV 队列，client_key 幂等、领任务带租约超时回收），Hark 调 MCP 工具 `hark_claim_tasks` / `hark_submit_reply` / `hark_heartbeat` 领任务交回复，Muse 侧取回复带【Hark】发回微信并登记 outbound_messages。secret 走 Workers 环境变量，内部入队/取回复 API 用独立的 `HARK_INTERNAL_SECRET` 请求头鉴权。备选：自有服务器挂载本地版 hark_mcp、邮箱桥、网页队列；临时链接不采用（地址变即断联）。Hark 未接通前 stub 规则不变。

## 主动推送

统一经 Sender，声明 backend=muse/hark/system 并加对应前缀（已有不重复）；成功或不确定均登记 outbound_messages 供引用路由；不更新粘性。token 过期转 ntfy 的告警不经微信分发层，但记录结果。

## 日志与审计

记录 ts、trace_id、batch_key、route_layer、matched_alias、quoted_message_id、registry_hit、sticky_backend/age、backend、latency、send_client_id/message_id/status、error_class。不记正文全文、context_token、session 与任何凭据；正文只记长度与哈希。

## 配置默认值

default_backend=muse；sticky_ttl_sec=600；quote_routing=true；fanout=true；prefix_each_bubble=true；outbound 保留 30 天/10000 条；hark_enabled=false（仅 stub）。以上待用户最终确认后可调。

## 回滚

dispatch_enabled=false 回 Muse 单后端；可逐层关 quote/sticky/fanout。回滚保留登记与审计，不启动第二个 poller，不双跑 daemon 与 hook。

## 验收要点

昵称单发、fanout 并发、引用追问、昵称与引用冲突、缓存外引用、粘性未过期/已过期、系统推送不改粘性、连发拆段、正文中间提及不触发、同批重投只回一次、一边超时另一边正常、主动推送后引用可识别、关 dispatch 回单后端。
