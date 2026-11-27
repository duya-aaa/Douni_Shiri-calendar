"""读取拾日的统一配置及可选的外部服务密钥。"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
Config = dict[str, Any]


def _read_object(path: Path) -> Config:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("配置文件必须包含 JSON 对象。")
    return value


def _merge(base: Config, overrides: Config) -> Config:
    result = dict(base)
    for name, value in overrides.items():
        previous = result.get(name)
        result[name] = _merge(previous, value) if isinstance(previous, dict) and isinstance(value, dict) else value
    return result


def config_path(path: str | Path | None = None) -> Path:
    selected = path if path is not None else os.environ.get("SHIRI_CONFIG")
    return Path(selected).expanduser().resolve() if selected else ROOT / "config.json"


def load_config(path: str | Path | None = None) -> Config:
    """读取模板、用户配置和明确支持的环境变量。月历启动只调用此函数。"""
    selected = config_path(path)
    config = _merge(_read_object(ROOT / "config.example.json"), _read_object(selected))
    for section, key, name in (
        ("calendar", "data_dir", "SHIRI_DATA_DIR"),
        ("ai", "base_url", "SHIRI_AI_BASE_URL"),
        ("ai", "model", "SHIRI_AI_MODEL"),
    ):
        if name in os.environ:
            config.setdefault(section, {})[key] = os.environ[name]
    config["_config_path"] = selected
    return config


def load_credentials(path: str | Path | None = None) -> None:
    """助手进程使用环境变量或同目录的密钥文件，环境变量优先。"""
    values = _read_object(config_path(path).with_name(".secrets.json"))
    if not all(isinstance(value, str) for value in values.values()):
        raise ValueError("密钥文件的值必须为字符串。")
    for name, value in values.items():
        os.environ.setdefault(name, value)


def _project_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return (ROOT / path).resolve()


def data_dir(config: Config) -> Path:
    return _project_path(config.get("calendar", {}).get("data_dir") or "data")


def _assistant_config(config: Config, section: str) -> Config:
    settings = dict(config.get(section, {}))
    settings.update(
        ai=dict(config.get("ai", {})),
        schedule=dict(config.get("schedule", {})),
        serverchan=dict(config.get("notify", {}).get("serverchan", {})),
        output_dir=str(data_dir(config) / section),
        _config_path=config.get("_config_path") or config_path(),
        _config_dir=str(ROOT),
        _project_config=config,
    )
    return settings


def chat_config(config: Config) -> Config:
    result = _assistant_config(config, "chat")
    wechat = dict(result.get("wechat", {}))
    for key in ("cli_path", "cli_config"):
        if wechat.get(key):
            wechat[key] = str(_project_path(wechat[key]))
    result["wechat"] = wechat
    email = config.get("email", {})
    result["email"] = {
        "enabled": bool(email.get("enabled")),
        "state_db": str(data_dir(config) / "email" / "state.sqlite3"),
        "merge_into_daily": email.get("merge_into_daily", True),
    }
    return result


def email_config(config: Config) -> Config:
    result = _assistant_config(config, "email")
    chat = config.get("chat", {})
    result["four_batch"] = {"enabled": bool(chat.get("enabled") and chat.get("four_batch", {}).get("enabled"))}
    return result


def configured_four_batch_times(schedule: Config, policy: Config) -> tuple[str, ...]:
    slots = ["08:00", "11:00", "17:00", "before_report"]
    if policy.get("slots", slots) != slots or len(schedule.get("slots", [])) != 1:
        raise ValueError("四批模式需要固定白天批次和单一日报截止时段。")
    cutoff = datetime.strptime(schedule["slots"][0], "%H:%M")
    delay = schedule.get("collect_delay_minutes", 5)
    if type(delay) is not int or delay < 0:
        raise ValueError("采集延迟必须是非负整数分钟。")
    evening = cutoff + timedelta(minutes=delay)
    clock = evening.strftime("%H:%M")
    if evening.date() != cutoff.date() or clock in slots[:3]:
        raise ValueError("晚间批次不能跨日或与白天批次重叠。")
    return (*slots[:3], clock)


def monitor_batch_times(config: Config) -> tuple[str, ...]:
    chat = config.get("chat", {})
    policy = chat.get("four_batch", {})
    if not chat.get("enabled") or not policy.get("enabled"):
        return ()
    try:
        return configured_four_batch_times(config.get("schedule", {}), policy)
    except (TypeError, ValueError, OverflowError):
        return ()
