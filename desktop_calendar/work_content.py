"""在桌面工作窗口中呈现日期、记录与原文。"""
from __future__ import annotations

import json
import re
import tkinter as tk
import webbrowser
from datetime import datetime, timedelta, timezone
from tkinter import ttk
from glass_view import ACCENT, CELL_OUTSIDE, CELL_RANGE, PANEL_BORDER, SECONDARY, TEXT
from typing import Any
from urllib.parse import urlsplit

Data = dict[str, Any]
SHANGHAI = timezone(timedelta(hours=8))
TASK_STATUS = {
    "pending": "待办", "doing": "进行中", "done": "已完成", "cancelled": "已取消",
    "deferred": "稍后确认", "accepted": "已接受", "ignored": "已忽略", "superseded": "已有更新",
}
QUEUE_STATUS = {
    "queued": "已加入待生成队列", "processing": "批次正在处理", "failed": "生成失败，等待下一批重试",
    "completed": "已有关联任务建议", "stale": "来源已更新，请重新核对",
}
SOURCE_STATUS = {
    "ok": "已检查", "success": "已检查", "complete": "已完成", "partial": "部分完成",
    "error": "暂时无法检查", "failed": "暂时无法检查", "unavailable": "暂不可用", "pending": "等待更新",
    "missing": "暂无记录", "skipped": "本次未检查", "disabled": "未启用", "not_configured": "尚未配置",
    "empty": "没有新消息", "cached": "沿用最近记录", "offline": "暂未连接", "unknown": "暂无记录",
}
FIELD_LABELS = {
    "title": "标题", "detail": "内容", "summary": "概述", "text": "说明", "content": "内容", "evidence": "依据",
    "action": "待办事项", "deadline": "原文期限", "time": "通知时间", "received": "收到时间", "received_at": "收到时间",
    "name": "来源", "source": "来源", "platform": "平台", "sender": "发送方", "subject": "主题", "group": "群组",
    "group_name": "群组", "url": "原文链接", "link": "原文链接", "href": "原文链接", "source_url": "来源链接",
    "original_url": "原文链接", "reason": "说明", "description": "说明", "old_deadline": "此前期限",
    "new_deadline": "新期限", "sources": "来源", "notice": "通知",
}
DATE_FIELDS = {"deadline", "old_deadline", "new_deadline", "time", "received", "received_at"}
LINK = re.compile(r"https?://[^\s<>\"'，。；！？、）】]+", re.I)


def structured(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def mapping(value: Any) -> Data:
    value = structured(value)
    return value if isinstance(value, dict) else {}


def records(value: Any) -> list[Data]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def instant(value: Any) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, SHANGHAI)
        if isinstance(value, str) and "T" in value:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed.astimezone(SHANGHAI)
    except (OSError, ValueError, OverflowError):
        pass
    return None


def date_text(value: Any, empty: str = "未设置期限") -> str:
    parsed = instant(value)
    return parsed.strftime("%Y-%m-%d %H:%M") if parsed else str(value) if value not in (None, "") else empty


def deadline_input(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", value):
        try:
            return int(datetime.fromisoformat(value).replace(tzinfo=SHANGHAI).timestamp())
        except (OSError, ValueError, OverflowError):
            pass
    raise ValueError("请输入有效的北京时间，格式为 YYYY-MM-DD HH:MM。")


def reader_text(value: Any) -> str:
    if isinstance(value, dict):
        lines = []
        for name, entry in value.items():
            if name in FIELD_LABELS and entry not in (None, "", [], {}):
                detail = date_text(entry) if name in DATE_FIELDS and isinstance(entry, (str, int, float)) else reader_text(entry)
                if detail:
                    lines.append(f"{FIELD_LABELS[name]}：{detail}")
        return "\n".join(lines)
    if isinstance(value, list):
        return "\n".join(filter(None, map(reader_text, value)))
    return "" if value is None else str(value)


def source_text(value: Any) -> str:
    value = structured(value)
    sources = value if isinstance(value, list) else [value] if value else []
    lines = []
    for source in sources:
        if isinstance(source, dict):
            keys = ("name", "source", "title", "platform")
            name = next((source[key] for key in keys if source.get(key)), "消息来源")
            detail = reader_text({key: val for key, val in source.items() if key not in keys})
            lines.append("\n".join(filter(None, (reader_text(name), detail))))
        else:
            lines.append(reader_text(source))
    return "\n\n".join(filter(None, lines))


def source_status(value: Any) -> str:
    status = str(value or "unknown")
    return SOURCE_STATUS.get(status) or (status if re.fullmatch(r"[\u3400-\u9fff\s，。；：、（）0-9]+", status) else "详见来源说明")


def weather_text(value: Any, report_at: Any) -> str:
    if not value:
        return "天气信息暂无"
    if isinstance(value, str):
        return f"天气记录（日期未提供） · {value}"
    weather = mapping(value)
    period = str(weather.get("period") or "").lower()
    shift = {"today": 0, "今天": 0, "今日": 0, "tomorrow": 1, "明天": 1, "明日": 1}.get(period)
    forecast = weather.get("date")
    report_time, forecast_time = instant(report_at), instant(forecast)
    if forecast_time:
        forecast = forecast_time.date().isoformat()
    if not forecast and report_time and shift is not None:
        forecast = (report_time.date() + timedelta(days=shift)).isoformat()
    if forecast:
        today = datetime.now(SHANGHAI).date()
        relative = {today.isoformat(): "（今日）", (today + timedelta(days=1)).isoformat(): "（明日）"}.get(str(forecast), "")
        stamp = f"{forecast}{relative}预报"
    else:
        stamp = "预报日期未提供"
    location = weather.get("city") or weather.get("location") or ""
    status = str(weather.get("status") or "").lower()
    if status in {"error", "failed", "failure", "unavailable", "missing", "disabled", "not_configured", "timeout", "offline", "empty"} or re.search("失败|不可用|错误|超时", status):
        return " · ".join(filter(None, (stamp, location, "天气暂不可用")))
    low, high = weather.get("low"), weather.get("high")
    temperature = weather.get("temperature", weather.get("temp"))
    if low not in (None, "") and high not in (None, ""):
        temperature_text = f"{low}～{high} ℃"
    elif low not in (None, ""):
        temperature_text = f"最低 {low} ℃"
    elif high not in (None, ""):
        temperature_text = f"最高 {high} ℃"
    else:
        temperature_text = f"{temperature} ℃" if temperature not in (None, "") else ""
    daypart = {"day": "白天", "daytime": "白天", "night": "夜间", "nighttime": "夜间", "白天": "白天", "夜间": "夜间"}.get(period)
    return " · ".join(filter(None, (stamp, daypart, location, weather.get("text") or weather.get("description") or weather.get("condition"), temperature_text)))


def report_notices(report: Data, report_hash: Any) -> list[tuple[Data, Data | None]]:
    notices = []
    for kind in ("notices", "email_items"):
        for index, notice in enumerate(report.get(kind) or []):
            if isinstance(notice, dict):
                reference = {"slot": report.get("slot"), "source_kind": kind, "index": index, "report_hash": report_hash} if report_hash else None
                notices.append(({**notice, "is_email": kind == "email_items"}, reference))
    return notices


def item_notice(item: Data) -> Data:
    notice = mapping(item.get("notice"))
    return {**notice, "deadline": notice.get("deadline") or item.get("deadline"), "is_backfill": item.get("is_backfill"),
            "possible_duplicate_of": item.get("possible_duplicate_of"), "evidence": item.get("evidence")}


def candidate_conflict(candidate: Data, current: Data) -> bool:
    if candidate.get("conflict") or candidate.get("status") == "superseded":
        return True
    if not candidate.get("target_task"):
        return False
    return (not current or current.get("status") in {"done", "cancelled"}
            or current.get("deadline") != candidate.get("old_deadline")
            or candidate.get("task_version") is not None and current.get("version") != candidate.get("task_version"))


class ReadingPane(ttk.Frame):
    """可选中和复制的正文。显式 HTTP(S) 链接由用户点击打开。"""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.text = tk.Text(self, wrap="word", padx=16, pady=12, height=12, undo=False, state="disabled",
                            font=("Microsoft YaHei UI", 10), background=CELL_OUTSIDE, foreground=TEXT,
                            insertbackground=TEXT, selectbackground=CELL_RANGE, selectforeground=TEXT,
                            relief="flat", highlightthickness=1, highlightbackground=PANEL_BORDER,
                            highlightcolor=ACCENT, spacing3=3)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("heading", font=("Microsoft YaHei UI", 11, "bold"), spacing1=7)
        self.text.tag_configure("note", foreground=SECONDARY)
        self.link_index = 0

    def clear(self) -> None:
        self.text.configure(state="normal")
        for tag in self.text.tag_names():
            if tag.startswith("source-link-"):
                self.text.tag_delete(tag)
        for name in self.text.window_names():
            self.nametowidget(name).destroy()
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def add(self, value: Any, style: str = "") -> None:
        content = reader_text(value)
        if not content:
            return
        self.text.configure(state="normal")
        pos = 0
        for match in LINK.finditer(content):
            self.text.insert("end", content[pos:match.start()], style)
            url = match.group()
            try:
                valid = bool(urlsplit(url).hostname)
            except ValueError:
                valid = False
            if valid:
                self.link_index += 1
                tag = f"source-link-{self.link_index}"
                self.text.tag_configure(tag, foreground=ACCENT, underline=True)
                self.text.tag_bind(tag, "<Enter>", lambda _: self.text.configure(cursor="hand2"))
                self.text.tag_bind(tag, "<Leave>", lambda _: self.text.configure(cursor="xterm"))
                self.text.tag_bind(tag, "<Button-1>", lambda _, link=url: webbrowser.open(link))
                self.text.insert("end", url, (style, tag) if style else tag)
            else:
                self.text.insert("end", url, style)
            pos = match.end()
        self.text.insert("end", content[pos:] + "\n", style)
        self.text.configure(state="disabled")

    def section(self, title: str, value: Any) -> None:
        body = reader_text(value)
        if body:
            self.add(title, "heading")
            self.add(body)

    def button(self, title: str, command: Any) -> None:
        self.text.configure(state="normal")
        self.text.window_create("end", window=ttk.Button(self.text, text=title, command=command), pady=4)
        self.text.insert("end", "\n")
        self.text.configure(state="disabled")
