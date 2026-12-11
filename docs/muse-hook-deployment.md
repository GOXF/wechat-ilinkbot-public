# Muse hook 部署方案（按源项目）

决定（2026-12-11）：按源项目 gfydfhcf/wechat-ilink-muse-bridge 的生产接法，桥搬到 Muse 运行时，Muse hook 驱动；不走东京 daemon 内嵌 Muse adapter 的自创通道。

## 架构

分层定死：先分发，后接模型。分发层只决定消息归谁，不关心模型怎么接；每个后端在分发之后用自己的方式接入。dispatcher.py 与桥的运行位置解耦，只吃入站批次、吐路由段与发送任务；Muse hook 只是 Muse 这个后端在分发之后的接入方式，不是分发本身。

微信 -> iLink 长轮询（ilink-watch.sh，每约 5 秒一轮，Muse 运行时内）
-> pending 队列落盘 -> 唤醒 worker
-> 三层分发（昵称 > 引用 > 粘性 > 默认 Muse）
-> 分发后各接各的模型：Muse 段由 Muse 本人处理（源项目 hook 认领契约）；Hark 段走 Hark adapter（stub 起步，账号后补）；系统段只登记主动推送、不更新粘性
-> ilink.py send 回微信（带后端前缀，出站登记）

- 单 poller：切换后东京 wxbridge daemon 停 poll，不双跑抢同一微信号
- 没消息不唤醒 Muse，不烧模型额度；服务器事件经 pending 注入或主动推送通道进来
- 数据目录在 Muse 工作区持久化；session.json 等同密码，永不入库/分享

## 切换顺序

1. Muse 侧准备（不影响东京现行服务）：克隆源桥、装依赖、preflight、hook 定义先禁用、dispatcher 与配置就绪
2. 定制行为处置清单确认：发帖入库、notify/ntfy 过期兜底、监控主动推送、wxwatch——逐项定移植到 Muse worker、保留东京侧经 MCP/事件通道、或放弃
3. 切换窗口：停东京 wxbridge 服务并确认 poll 进程消失
4. Muse 侧登录：优先评估安全迁移现有登录态；不行则重新扫码登录 + 10 分钟内发首条消息绑定 owner（唯一需主人动手的一步）
5. 启用 hook，观察 heartbeat 与 pending 队列
6. 验收：微信发消息单条回复、连发合并、昵称/引用/粘性分发、主动推送、Hark stub、token 过期告警路径
7. 回滚：禁用 hook、等 heartbeat 陈旧、重启东京 wxbridge；数据目录与备份保留

## 已知代价

- Hark 分发挂在 Muse worker 下：Muse 离线时 Hark 也停（与东京中立分发相比的取舍，已接受）
- 东京定制行为不自动跟过来，须按第 2 步逐项处置
- 管理界面数据随桥到 Muse 侧；界面形态（Muse 内页面或本地服务）另定，安全底线不变：不裸奔公网、不显示凭据原文

## 源项目版本跟踪

- 2026-12-08：社区改编链接（Grok Bot 版）
- 2026-11-23：修复发送静默失败（要求 message_id、no_echo 回显核对）、channel_version 2.4.10、损坏状态文件不覆盖
- 部署时以源仓库 main 最新为准，东京旧 checkout 只作定制行为参考，不直接搬代码
