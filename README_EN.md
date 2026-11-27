# Shiri

[简体中文](README.md)

Shiri is a Windows desktop calendar with optional AI briefing assistants. The calendar, tasks, timetable, and assistant results are stored locally.

- **Calendar and timetable only**. Start the desktop app to create, edit, complete, or delete tasks, set multi-day dates and colors, review overdue and undated tasks, receive reminders, and import or adjust a timetable. No account, config file, or model API is required.
- **Calendar plus assistants**. Collect from QQ through OneBot 11, a local WeChat database, or IMAP. Use a configured OpenAI-compatible endpoint to produce briefings and task suggestions. The workbench shows reports and run status and lets you turn pending suggestions into local tasks.

## Install and start

Use Windows 10 or 11 and Python 3.12 or later with Tcl/Tk. Run these commands in PowerShell from the project root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe desktop_calendar/main.py
```

The calendar runs with the Python standard library and Tcl/Tk. The full requirements also install IANA time zone data and the optional WeChat CLI dependencies.

Click the system tray icon to interact with the calendar. Use **+ New task** in the right sidebar, the plus button on a day cell, or drag over a range of days. The timetable tab imports `.ics` files and WakeUp `.wakeup_schedule` exports and supports recurring course edits and one-day overrides.

## Enable an AI assistant

```powershell
Copy-Item config.example.json config.json
Copy-Item .secrets.example.json .secrets.json
```

Use `config.json` to set features, sources, schedules, and the model. In `ai`, set `enabled: true`, the model ID, and the API base URL, which typically ends with `/v1`. Use the endpoint details from OpenAI, DeepSeek, Ollama, or another compatible provider. Set `AI_API_KEY` in `.secrets.json` or in the process environment. Local providers that do not require authentication can leave this empty. Environment variables take precedence over values in the secrets file. `SHIRI_AI_BASE_URL`, `SHIRI_AI_MODEL`, and `SHIRI_DATA_DIR` override their respective settings.

- **QQ**. Install and run your own OneBot 11 HTTP service, such as NapCat or SnowLuma. Enable `chat.enabled` and `chat.qq.enabled`, then enter the loopback service port, groups, and matching token. The defaults are the `napcat` provider and `NAPCAT_TOKEN`. For SnowLuma use `snowluma` and `SNOWLUMA_TOKEN` in `provider` and `token_env`. Group entries need an `id` and can have a `name`. Run `python run-local.py chat --list-qq-groups` to list the signed-in account's groups.
- **WeChat**. Sign in to your own desktop WeChat client. Run `python wechat-cli-plus/entry.py init` to configure local reading. See the [component documentation](wechat-cli-plus/README.md). Enable `chat.enabled` and `chat.wechat.enabled`, then supply `chat.wechat.groups` entries with `name` or `talker`.
- **Email**. Enable IMAP with your mail provider and set `email.enabled`. Add entries to `email.mailboxes` with `id`, `host`, `username`, and `password_env`. IMAP over TLS defaults to port 993. Put the app password in `MAIL_AUTH_CODE` and set `password_env` to that name. For multiple accounts, give each account its own environment variable.
- **Push and proxy**. To use ServerChan, enable `notify.serverchan.enabled` and configure `SERVERCHAN_SENDKEY`. HTTP requests use environment or system proxy settings. `network.direct_hosts` contains only loopback addresses by default. Add specific hostnames when your TUN setup requires a direct connection.

Start the assistants you need in separate PowerShell windows:

```powershell
.\.venv\Scripts\python.exe run-local.py chat
.\.venv\Scripts\python.exe run-local.py email
```

In email-only mode, the mail assistant uses `schedule.daily_at` and publishes suggestions to the pending review list. When the chat assistant runs in four-batch mode, it also processes enabled mailboxes and generation requests submitted from report cards. Use `--once` to check for due work and exit. For chat, `--collect-only --once` runs only the collection step. A running process follows the configured schedule. To run at Windows sign-in, create a Task Scheduler logon task pointing to this project's `.venv\Scripts\pythonw.exe`. Set its arguments to `run-local.py chat` or `run-local.py email` and its working directory to the project root.

## Layout and data

| Path | Purpose |
| --- | --- |
| `desktop_calendar/` | Calendar, workbench, timetable, and Windows reminders |
| `agent_chat_assist/` | QQ and WeChat collection, briefings, and batch scheduling |
| `agent_email_assist/` | IMAP collection and email briefings |
| `wechat-cli-plus/` | Optional bundled WeChat CLI source |
| `local_store.py` / `project_config.py` | Shared SQLite storage and configuration |
| `data/` | Local tasks, timetable, reports, collection cache, and reminder history |

When optional assistants are disabled, the reports, run monitor, and suggestions views show setup instructions. To back up local state, close the programs and copy the entire data directory. Keep real configurations, credentials, databases, logs, and timetable exports on your machine. External models and notification providers receive the content needed for processing when you enable them. Use only sources you are authorized to process.

Shiri's original code uses the [MIT License](LICENSE). The bundled [wechat-cli-plus](https://github.com/maomao3334/wechat-cli-plus) retains its [Apache License 2.0](wechat-cli-plus/LICENSE).
