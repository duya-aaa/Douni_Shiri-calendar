# 拾日 Shiri

[English](README_EN.md)

拾日是 Windows 桌面月历和可选的 AI 简报助手。月历、待办、课表和助手结果保存在本机。

- **只用月历和课表**：打开桌面程序即可新增、修改、完成或删除任务，设置跨天日期和颜色，查看逾期与未定日期，接收到期提醒，导入课表及调整单日课程。无需账号、配置文件或模型 API。
- **月历加 AI 助手**：按需从 QQ OneBot、微信本地库或 IMAP 邮箱采集，用配置的 OpenAI 兼容接口生成简报与任务建议。在工作台查阅日报、查看运行监控，将待确认建议转为本地待办。

## 安装与启动

需要 Windows 10/11、Python 3.12 或更新版本，以及 Python 自带的 Tcl/Tk。使用 PowerShell 在项目根目录执行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe desktop_calendar/main.py
```

仅使用月历时，Python 标准库和 Tcl/Tk 即可提供桌面功能。完整依赖清单另含 IANA 时区数据和可选微信 CLI 依赖。

点击系统托盘图标进入交互模式。右侧「+ 新建任务」为选中日期创建任务，也可通过日期格加号或跨格拖拽创建。工作台的「课表」页可导入 `.ics` 或 WakeUp 导出的 `.wakeup_schedule`，编辑周期课程或仅调整某一天。

## 启用 AI 助手

```powershell
Copy-Item config.example.json config.json
Copy-Item .secrets.example.json .secrets.json
```

`config.json` 集中管理功能开关、渠道、时间和模型。在 `ai` 中设置 `enabled: true`、模型标识与接口根地址，根地址通常以 `/v1` 结尾。OpenAI、DeepSeek、Ollama 和其他兼容网关均可按接口说明设置。将模型密钥写入 `.secrets.json` 的 `AI_API_KEY`，或设置同名环境变量。Ollama 等本地接口若无需认证，可留空。环境变量优先于同名密钥文件的值。也可用 `SHIRI_AI_BASE_URL`、`SHIRI_AI_MODEL` 和 `SHIRI_DATA_DIR` 覆盖对应配置。

- **QQ**。自行安装并运行支持 OneBot 11 HTTP 的服务，例如 NapCat 或 SnowLuma。设置 `chat.enabled` 和 `chat.qq.enabled`，填写本机服务端口、群列表以及与服务一致的 Token。默认使用 `napcat` 协议和 `NAPCAT_TOKEN`。使用 SnowLuma 时将 `provider` 和 `token_env` 分别改为 `snowluma`、`SNOWLUMA_TOKEN`。群项包含 `id`，可加 `name`。可用 `python run-local.py chat --list-qq-groups` 查看已登录账号的群列表。
- **微信**。保持自己的微信客户端已登录。可运行 `python wechat-cli-plus/entry.py init` 初始化本机微信读取配置，具体要求见 [微信组件文档](wechat-cli-plus/README.md)。设置 `chat.enabled`、`chat.wechat.enabled` 和 `chat.wechat.groups`，群项可用 `name` 或 `talker`。
- **邮件**。在邮箱服务商处开通 IMAP，开启 `email.enabled`。在 `email.mailboxes` 中添加账号，其字段包括 `id`、`host`、`username` 和 `password_env`。IMAP SSL 默认端口为 993。把授权码放在 `MAIL_AUTH_CODE`，并把 `password_env` 指向它。多账号可分别指定不同的环境变量名。
- **推送和代理**。需要 Server酱时，开启 `notify.serverchan.enabled` 并配置 `SERVERCHAN_SENDKEY`。HTTP 代理默认采用系统或环境设置，`network.direct_hosts` 默认只有回环地址。使用 TUN 时，可按实际网络配置添加需直连的域名。

在单独的 PowerShell 窗口运行需要的助手。

```powershell
.\.venv\Scripts\python.exe run-local.py chat
.\.venv\Scripts\python.exe run-local.py email
```

只启用邮件时，邮件助手按 `schedule.daily_at` 调度，并把建议写入「待确认」。启用聊天四批时，由聊天进程统一处理已启用的邮件渠道，以及通过日报卡片「设置为任务」提交的生成请求。使用 `--once` 可检查一次当前到期批次并退出。聊天的 `--collect-only --once` 只执行采集。常驻运行按配置时间处理。需要随 Windows 登录运行时，可在任务计划程序中新建登录触发任务，程序使用本项目的 `.venv\Scripts\pythonw.exe`，参数为 `run-local.py chat` 或 `run-local.py email`，起始位置为项目根目录。

## 目录和数据

| 路径 | 用途 |
| --- | --- |
| `desktop_calendar/` | 月历、工作台、课表和 Windows 提醒 |
| `agent_chat_assist/` | QQ、微信采集、简报和四批调度 |
| `agent_email_assist/` | IMAP 采集和邮件简报 |
| `wechat-cli-plus/` | 内置的可选微信 CLI 源码 |
| `local_store.py` / `project_config.py` | 共享 SQLite 存储及统一配置 |
| `data/` | 本机待办、课表、日报、采集缓存和提醒历史 |

未启用助手时，工作台的日报、运行监控和候选页提供配置引导。需要备份时应在程序退出后备份整个数据目录。真实配置、密钥、本机数据库、日志和导出课表应保留在本机。开启外部模型和推送会把用于处理的内容发送给所选服务，请只启用自己有权处理的来源。

拾日自有代码按 [MIT License](LICENSE) 发布。内置 [wechat-cli-plus](https://github.com/maomao3334/wechat-cli-plus) 保留其 [Apache License 2.0](wechat-cli-plus/LICENSE)。
