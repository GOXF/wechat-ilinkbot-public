# 参考项目与借鉴点

分发先行、模型后接。后端清单：Muse、Hark、Grok（均可 stub 起步，逐个接通验收）。

## 源项目 gfydfhcf/wechat-ilink-muse-bridge

生产接法 Muse hook：ilink-watch.sh 轻量轮询、pending 落盘、唤醒 Muse 认领、发送前合并、幂等键、驱动锁。Muse 段按此接入。版本跟踪见 muse-hook-deployment.md。

## Grok Bot 版 JiahaoZhang2001/wechat-ilink-grokbot-bridge

源项目改编，不改 ilink.py，新增 drivers/grokbot：轮询进程先把批次原子写入 pending 队列、commit 游标，再 POST 签名 webhook 只负责唤醒 Grok Bot routine，routine 认领处理后用 ilink.py 回复；webhook 失败不删队列、退避重试；唤醒可重复、回复靠认领与发送幂等键防重复。webhook 密钥只放 secrets 文件（0600），正文不含消息与密钥。

借鉴到本项目：Grok 段分发后走同一模式——落盘队列 + 签名 webhook 唤醒 + 认领防重；密钥进密码库/secrets，仓库只放占位。Grok 未接通前 stub 回复待接通，不由其他后端冒充。

## jeffkit/ilink-hub

一个微信号多后端的 iLink 多路复用 hub：唯一 poller、透明代理模拟 iLink API、虚拟 token、context-token 映射不外泄、命令路由、有界队列、Web 管理面板、管理员认证、健康检查与离线标记、后端全离线时友好兜底回复。

借鉴：管理界面的客户端管理/配置复制、队列上限、离线兜底、健康标记；真实 context token 永不暴露给后端与界面。

## AaronWong1999/hermesclaw

同一微信号多开三个 agent：唯一 iLink poller + 本地代理让各 gateway 以为在连真实 iLink，命令切换与多开模式。

借鉴：单 poller 多大脑的成熟形态、显式命令切换与 fanout 表达；与本项目昵称分发互补（昵称更自然，命令更明确，可并存）。

## 不照搬的

- 不引入透明代理模拟整套 iLink API（本项目后端是 adapter，不是现成 gateway，复杂度不值）
- 不让任一后端独占 poller；分发层是唯一入口，后端只接分发后的段
