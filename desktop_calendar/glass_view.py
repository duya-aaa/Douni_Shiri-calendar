from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any


BEIJING = timezone(timedelta(hours=8))
PANEL = "#192434"
PANEL_BORDER = "#526075"
CELL = "#303c4b"
CELL_OUTSIDE = "#273343"
CELL_HOVER = "#415164"
CELL_RANGE = "#235060"
CONTROL = "#39485a"
TEXT = "#f4f7fb"
SECONDARY = "#bec9d7"
MUTED = "#8897aa"
ACCENT = "#22d3ee"
GREEN = "#56d9a1"
PALETTE = (
    ("珊瑚橙", "#e06c53"), ("琥珀黄", "#eaa84f"), ("薄荷绿", "#56b780"),
    ("靛蓝", "#4b6cb7"), ("紫罗兰", "#8b68d6"), ("电光青", "#06b6d4"),
)


def course_finish(day: date, course: dict[str, Any]) -> datetime:
    return datetime.combine(day, time.fromisoformat(course["end_time"]), BEIJING)


def course_is_finished(day: date, course: dict[str, Any], now: datetime) -> bool:
    local = now.astimezone(BEIJING)
    return day == local.date() and local >= course_finish(day, course)


@dataclass(frozen=True)
class CalendarTask:
    data: dict[str, Any]
    start: date | None
    end: date | None
    due: datetime | None
    color: str

    @property
    def key(self) -> Any:
        return self.data["id"]

    @property
    def title(self) -> str:
        return str(self.data.get("title") or "未命名任务")

    @property
    def done(self) -> bool:
        return self.data.get("status") == "done"

    def covers(self, day: date) -> bool:
        return self.start is not None and self.end is not None and self.start <= day <= self.end


def read_tasks(tasks: list[dict[str, Any]]) -> list[CalendarTask]:
    result = []
    for task in tasks:
        if task.get("status") not in {"pending", "doing", "done"} or "id" not in task:
            continue
        try:
            due = datetime.fromtimestamp(task["deadline"], BEIJING)
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            due = None
        try:
            start, end = date.fromisoformat(task["start_day"]), date.fromisoformat(task["end_day"])
            if start > end:
                raise ValueError("结束日期早于开始日期")
        except (KeyError, TypeError, ValueError):
            start = end = due.date() if due is not None else None
        color = task.get("color")
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
            color = PALETTE[3][1]
        result.append(CalendarTask(task, start, end, due, color.lower()))
    return result


@dataclass(frozen=True)
class WeekBar:
    task: CalendarTask
    left: int
    right: int
    lane: int
    continues_left: bool
    continues_right: bool


def week_bars(tasks: list[CalendarTask], first: date) -> list[WeekBar]:
    last = first + timedelta(days=6)
    spans = []
    for task in tasks:
        start, end = task.start, task.end
        if start is not None and end is not None and start <= last and end >= first:
            spans.append((max(start, first), min(end, last), start, end, task))
    spans.sort(key=lambda span: (span[0], span[2], span[4].done, -span[3].toordinal(), str(span[4].key)))
    lanes: list[int] = []
    result = []
    for start, end, original_start, original_end, task in spans:
        left, right = (start - first).days, (end - first).days
        lane = next((index for index, last_col in enumerate(lanes) if last_col < left), len(lanes))
        if lane == len(lanes):
            lanes.append(right)
        else:
            lanes[lane] = right
        result.append(WeekBar(task, left, right, lane, original_start < first, original_end > last))
    return result


def blend(color: str, background: str, alpha: float) -> str:
    channels = [
        round(int(color[index:index + 2], 16) * alpha + int(background[index:index + 2], 16) * (1 - alpha))
        for index in (1, 3, 5)
    ]
    return "#" + "".join(f"{channel:02x}" for channel in channels)
