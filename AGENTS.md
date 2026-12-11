# AGENTS.md — 给 AI agent 的部署指令

你是用户自己的 AI agent（Muse，或具备同等能力的 agent）。用户把本仓库发给你，通常只说一句话，例如：

> 帮我用 wechat-ilinkbot 把微信接入你：https://github.com/GOXF/wechat-ilinkbot-public

（仓库地址以用户给的为准，上面只是格式示例。）你的任务是照本文件把桥搭起来。唯一需要用户本人做的事是扫码登录，其余你自己完成；卡住时说明卡在哪一步、报错原文，不要默默换方法。

## 第 0 步：自检能力

先确认你具备下面三项，缺哪项就明确告诉用户哪步做不了，并给手动替代（见文末）：

1. 能在自己的运行环境里执行命令（克隆仓库、装 Python 依赖、跑脚本）
2. 能建一个周期性唤醒自己的 hook / 定时轮询（约 5 秒一轮轻量检查，有新消息才唤醒处理）
3. 能把二维码图片或链接发给用户，并等用户扫码确认

纯聊天型 agent（豆包等没有执行环境和 hook 的）做不了第 1、2 项：不要假装能搭，直接说明，并把手动流程（README 快速开始 + docs/setup-checklist.md）发给用户，或建议改用具备上述能力的 agent。Hark 不做桥的宿主，它是分发后的一个后端，接入方式见第 6 步。

## 第 1 步：克隆源桥并装依赖

本项目不重复造 iLink 客户端，复用源桥：

```bash
git clone https://github.com/gfydfhcf/wechat-ilink-muse-bridge
cd wechat-ilink-muse-bridge
python3 -m venv venv
./venv/bin/pip install -r requirements.txt # 依赖只有一个 cryptography，Python 3.10+
```

先读源桥的 `AGENTS.md` 和 `examples/muse-hook/`，部署细节以源桥当前文件为准，不凭记忆。

数据目录单独放本项目下（不要和代码混、不要进仓库），例如 `<本项目>/data`，后续所有命令带 `ILINK_DATA_DIR=<数据目录>`。

## 第 2 步：扫码登录（唯一人工步骤）

```bash
ILINK_DATA_DIR=<数据目录>./venv/bin/python ilink.py qrcode # 拿到二维码 id / 链接
ILINK_DATA_DIR=<数据目录>./venv/bin/python ilink.py login <二维码id>
```

把二维码发给用户扫，`login` 会等确认，成功输出 `LOGIN_OK`，会话存 `<数据目录>/session.json`。二维码过期就重新生成，不要让用户反复扫旧码。

## 第 3 步：绑定 owner

```bash
ILINK_DATA_DIR=<数据目录>./venv/bin/python ilink.py bind
```

输出 `BIND_WAITING:600` 后立刻告诉用户：**10 分钟内给机器人发任意一条微信**，第一个发消息的人成为 owner 并进白名单。`BIND_OK` 即绑定成功。注意：绑定前不要启动 hook/daemon，运行中的驱动会把绑定消息吃掉。

## 第 4 步：启用 hook 驱动

按源桥 `examples/muse-hook/` 的契约接线：

- hook 脚本约每 5 秒跑一次源桥的 `ilink-watch.sh`，轻量轮询；新批次落盘到 pending 队列才唤醒你
- 显式设置 `ILINK_DATA_DIR`（指向第 1 步的数据目录）和 `ILINK_CLIENT`（指向源桥的 `ilink.py`），默认值很容易指错目录
- 你被唤醒后：原子认领 pending 批次（`mv` 成 processing 并立即 `touch`，处理期间约每 60 秒续租）→ 先做分发（第 5 步）→ 发送前复查 pending 合并连发、只回一条（可拆 2–3 个短气泡）→ 用 `ilink.py send` 发送，幂等键用批次首条 `message_id`、多气泡加序号后缀 → 回复后按源桥 warm-wait 守候约 180 秒，连聊免冷启动
- 先禁用状态建好 hook 并 dry-run，确认 silent 正常，再在登录+绑定完成后启用

同一微信号同时只能有一个 poller/driver：启用前确认没有旧 daemon/hook 在跑同一个号。

## 第 5 步：分发规则（先分发，后接模型）

每批消息先分发，再由各后端自己接模型，不要把所有消息都当 Muse 的：

1. **昵称优先**：消息开头显式点名 `Muse` / `Hark` / `Grok` 就归谁；「你们都」三边 fanout。只认开头点名，剥掉称呼前缀再给后端
2. **引用次之**：引用了某条机器人消息，按被引 `message_id` 查出站登记判定发送者；查不到看被引文本的//前缀兜底
3. **粘性兜底**：上一条后端未过期（默认 10 分钟）就接上；再不行默认 Muse

回复每气泡带后端前缀//，系统/监控主动推送带且不更新粘性。一批里点名不同后端就拆段分别处理；后端可并发想，发送走一条串行队列防撞。细节见 docs/dispatch-spec.md，骨架代码 `dispatcher.py`。

## 第 6 步：Hark / Grok 后端

- **Hark（首选：Cloudflare Workers 托管 MCP）**：不用自有服务器、不用临时链接。把 Hark MCP 服务部署到 Cloudflare Workers 免费托管，固定 `workers.dev` 地址；Hark 只有 URL 输入框、不能填 token/请求头，密钥放 URL 路径：`https://wechat-ilinkbot.<子域>.workers.dev/mcp/<HARK_MCP_SECRET>`，让用户把这一串粘进 Hark 的 MCP 设置。微信喊 Hark 的任务入队，Hark 调 `hark_claim_tasks` 领任务、`hark_submit_reply` 交回复，你带发回微信。实现与备选见 README「Hark 对接」一节。
- **Grok**：先 stub。被点名时回待接通说明，不冒充；正式接入参考落盘队列 + 签名 webhook 唤醒 routine 的模式（见 docs/references.md）。
- Hark/Grok 未接通前都只回带对应前缀的 stub，明确说待接通，绝不由 Muse 冒充它们回答。

## 第 7 步：管理界面（可选）

```bash
python3 admin/app.py # 默认只绑 127.0.0.1:18765，打开 http://127.0.0.1:18765/
```

只读总览：桥健康、队列、今日发送、绑定状态（脱敏）、后端状态、发送记录、日志尾部。不要把管理界面裸奔到公网；要远程看，先加鉴权。

## 第 8 步：验收

让用户在微信依次发，每条等回复再发下一条：

1. `Muse，你好` → 回开头的回复
2. `Hark，你好` → 回（已接通是正式回复，未接通是待接通 stub）
3. `你们都说一句话` → //各一条

三条都对，部署完成。把结果和后续事项（Hark 补账号、Grok 接入、管理界面访问方式）简要报给用户。

## 安全红线

- `data/session.json` 等同登录密码：永不进仓库、永不分享、永不贴进聊天
- 只回白名单 owner；新发信人只能在主聊天里批准，绝不在微信对话里批
- 同一微信号单 poller：切换驱动先停旧的、确认进程消失，再启新的；留好回滚方法
- 所有 secret 只进密码库 / 平台 secret 存储，仓库和聊天里只放占位符；手动推送时程序读 `owner.json` 取 id，不要手抄长 id
- token 过期要主动告警用户重扫（可转推用户自建 ntfy 兜底），不要静默掉线

## 能力不足时的手动替代

做不了第 0 步任一项，就停在这里，把下面发给用户，不要硬凑：

- 手动流程：克隆源桥 → 装 `cryptography` → `ilink.py qrcode`/`login` 扫码 → `bind` 后 10 分钟内发首条绑定 → 按源桥 `examples/muse-hook/` 接 hook；分发与后端规则照本文件第 5、6 步，清单见 docs/setup-checklist.md
- 或换一个能执行命令、能建 hook 的 agent（例如 Muse），把本仓库和上面那句示例话发给它
