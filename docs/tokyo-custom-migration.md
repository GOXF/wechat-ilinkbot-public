# 东京定制行为迁移清单（切换后待处置）

背景：2026-12-11 16:01 桥切到 Muse 侧，东京 wxbridge 已停（未 disable，可回滚），wxwatch.timer 已 stop+disable。东京 daemon 的定制行为不会自动跟过来，逐项定：移植到 Muse worker / 保留东京侧经事件通道触达 / 放弃。

## 现在正在坏的

- **nsnotify NodeSeek 推送**：每 3 分钟尝试推送、持续失败（2026-12-11 18:21 查到），NodeSeek 通知现在到不了微信。恢复路径：东京侧事件经通道送到 Muse 侧，再由 Muse 侧 proactive 发出（带前缀、登记出站、不更新粘性）。这是唯一已确认在丢消息的一项，建议最先恢复。

## 入站 5 个定制 hook（原 daemon，命中不消费消息）

| Hook | 原行为 | 迁移要点 |
|---|---|---|
| NSREPLY | 引用 NodeSeek 推送回复 → wxreply.py 秒级处理回推 | 引用识别在 Muse 分发层已有（注册表+前缀兜底）；处理脚本在东京，需事件通道把引用回复送回东京执行，或把脚本逻辑搬到 Muse 侧 |
| IPSWITCH | 换 IP 指令 → ipswitch.py | 指令只能在东京执行，必须有回东京的通道；注意权限校验，别让普通聊天误触发 |
| SBREPLY | → sbreply.py | 同 NSREPLY，先确认脚本依赖再定搬或通道 |
| STOCKCMD | 补货指令 → stockwatch/cmd.py | 同上 |
| NSPOST | 「发帖」开头入库，Hark 每小时改写发 NodeSeek | 入库文件在东京；Muse 侧收到后需写入东京 inbox，或改入库位置并同步改 Hark 定时任务读取处 |

## 出站与兜底

- **notify.py push** 是原系统主动推送唯一出口（stockwatch、nsnotify、ipwatch、wxwatch 共用）。收编点就这一个：改成把事件送 Muse 侧统一发出，调用方不用逐个改。
- **ntfy 兜底**：微信 token 过期时转推自建 ntfy，用户明确要保留。桥在 Muse 侧后需重新接：hook 的 token 过期告警 → ntfy。不要为了测试故意弄断微信登录。
- **wxwatch**：原负责过期检测+拉起 wxbridge。桥不在东京后，拉起职责取消，只剩过期检测并入上一项。

## 建议顺序

1. nsnotify 推送恢复（正在丢消息）
2. ntfy 过期兜底（微信掉了能知道）
3. NSPOST 入库（发帖流水线）
4. NSREPLY / SBREPLY / STOCKCMD / IPSWITCH（按使用频率）

每项动手前先只读核对东京脚本现状，不凭记忆改；通道方案（MCP / 事件推送 / 其他）定了再施工。
