"""课表的独立存储、导入和单日查询。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections import defaultdict
from contextlib import suppress
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterator
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

Json = dict[str, Any]
DEFAULT_MAX_WEEKS = 20
CLASS_TEXT_FIELDS = ("room", "teacher", "note")
MODIFY_FIELDS = ("start_time", "end_time", "room", "note")
BEIJING = timezone(timedelta(hours=8))
WEEKDAYS = {name: number for number, name in enumerate(("MO", "TU", "WE", "TH", "FR", "SA", "SU"))}


def empty_schedule() -> Json:
    return {
        "semester_start_monday": "",
        "max_weeks": DEFAULT_MAX_WEEKS,
        "time_table": {},
        "courses": [],
        "overrides": [],
    }


def _mapping(value: Any, label: str) -> Json:
    if not isinstance(value, dict):
        raise ValueError(f"{label}应为对象")
    return value


def _records(value: Any, label: str) -> list[Json]:
    if not isinstance(value, list):
        raise ValueError(f"{label}应为列表")
    return [_mapping(item, label) for item in value]


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _integer(value: Any, label: str, *, minimum: int = 1) -> int:
    if type(value) is int or isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        result = int(value)
        if result >= minimum:
            return result
    raise ValueError(f"{label}应为大于或等于 {minimum} 的整数")


def _date(value: Any, label: str) -> date:
    try:
        return date.fromisoformat(_text(value))
    except ValueError as exc:
        raise ValueError(f"{label}应为有效日期（YYYY-MM-DD）") from exc


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _clock(value: Any, label: str) -> str:
    match = re.fullmatch(r"([0-9]{1,2}):([0-9]{1,2})", _text(value))
    if match is not None:
        hour, minute = map(int, match.groups())
        if hour < 24 and minute < 60:
            return f"{hour:02d}:{minute:02d}"
    raise ValueError(f"{label}应为有效时间（HH:MM）")


def _time_range(start: Any, end: Any) -> dict[str, str]:
    start_time, end_time = _clock(start, "开始时间"), _clock(end, "结束时间")
    if end_time <= start_time:
        raise ValueError("结束时间须晚于开始时间")
    return {"start_time": start_time, "end_time": end_time}


def _metadata(record: Json) -> Json:
    source = record.get("source", "manual")
    if source not in ("import", "manual"):
        raise ValueError("课表条目的来源应为 import 或 manual")
    return {
        "id": _text(record.get("id")) or uuid4().hex,
        "source": source,
        "updated_at": _text(record.get("updated_at")) or datetime.now(timezone.utc).isoformat(),
    }


def _week_type(value: Any) -> str | list[int]:
    if isinstance(value, (list, tuple)):
        weeks = sorted({_integer(week, "周次") for week in value})
        if weeks:
            return weeks
    elif (key := _text(value).lower()) in ("all", "odd", "even"):
        return key
    raise ValueError("周次应为每周、单周、双周或非空的离散周次")


def _lesson_details(record: Json) -> Json:
    name = _text(record.get("name"))
    if not name:
        raise ValueError("课程名称不能为空")
    return {
        "name": name,
        **_time_range(record.get("start_time"), record.get("end_time")),
        **{field: _text(record.get(field)) for field in CLASS_TEXT_FIELDS},
    }


def normalize_course(course: Json) -> Json:
    course = _mapping(course, "长期课程")
    weekday = _integer(course.get("weekday"), "星期")
    if weekday > 7:
        raise ValueError("星期应为 1 至 7")
    week_type = _week_type(course.get("week_type", "all"))
    default_start = week_type[0] if isinstance(week_type, list) else 1
    start_week = _integer(course.get("start_week", default_start), "开始周")
    default_end = week_type[-1] if isinstance(week_type, list) else start_week
    end_week = _integer(course.get("end_week", default_end), "结束周")
    if end_week < start_week:
        raise ValueError("结束周须大于或等于开始周")
    if isinstance(week_type, list) and (week_type[0] < start_week or week_type[-1] > end_week):
        raise ValueError("离散周次须位于开始周至结束周之间")
    return {
        **_metadata(course),
        **_lesson_details(course),
        "weekday": weekday,
        "start_node": _integer(course.get("start_node", 1), "开始节次"),
        "step": _integer(course.get("step", 1), "节数"),
        "start_week": start_week,
        "end_week": end_week,
        "week_type": week_type,
    }


def normalize_override(override: Json) -> Json:
    override = _mapping(override, "临时调整")
    action = override.get("action")
    entry = {
        **_metadata(override),
        "date": _date(override.get("date"), "调整日期").isoformat(),
        "action": action,
    }
    if action == "add":
        return {**entry, **_lesson_details(override)}
    if action not in ("modify", "cancel"):
        raise ValueError("临时调整应为修改、停课或加课")
    entry["course_id"] = _text(override.get("course_id"))
    if not entry["course_id"]:
        raise ValueError("修改或停课须指定长期课程")
    if action == "modify":
        for field in MODIFY_FIELDS:
            if field in override:
                entry[field] = (
                    _clock(override[field], "调整时间") if field.endswith("_time") else _text(override[field])
                )
        if "start_time" in entry and "end_time" in entry:
            _time_range(entry["start_time"], entry["end_time"])
    return entry


def _normalize_schedule(value: Json) -> Json:
    value = _mapping(value, "课表")
    start = _text(value.get("semester_start_monday"))
    if start:
        first_day = _date(start, "第 1 周周一")
        if first_day.weekday() != 0:
            raise ValueError("第 1 周开始日期须为周一")
        start = first_day.isoformat()
    time_table = {}
    for node, entry in _mapping(value.get("time_table", {}), "节次时间表").items():
        slot = _mapping(entry, "节次时间")
        time_table[str(_integer(node, "节次"))] = _time_range(slot.get("start_time"), slot.get("end_time"))
    courses = [normalize_course(item) for item in _records(value.get("courses", []), "长期课程")]
    overrides = [normalize_override(item) for item in _records(value.get("overrides", []), "临时调整")]
    ids = {entry["id"] for entry in courses + overrides}
    if len(ids) != len(courses) + len(overrides):
        raise ValueError("课表中存在重复的条目 ID")
    by_id = {course["id"]: course for course in courses}
    for change in overrides:
        course = by_id.get(change.get("course_id", ""))
        if change["action"] == "modify" and course is not None:
            _time_range(change.get("start_time", course["start_time"]), change.get("end_time", course["end_time"]))
    return {
        "semester_start_monday": start,
        "max_weeks": _integer(value.get("max_weeks", DEFAULT_MAX_WEEKS), "最大学周数"),
        "time_table": time_table,
        "courses": courses,
        "overrides": overrides,
    }


class ScheduleStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._signature: tuple[int, int, int, int] | None = None
        self._value = empty_schedule()

    @staticmethod
    def _file_signature(stat: os.stat_result) -> tuple[int, int, int, int]:
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino

    def read(self) -> Json:
        with self._lock:
            try:
                signature = self._file_signature(self.path.stat())
                if signature != self._signature:
                    with self.path.open(encoding="utf-8-sig") as handle:
                        seen = self._file_signature(os.fstat(handle.fileno()))
                        value = json.load(handle)
                    if not isinstance(value, dict) or not empty_schedule().keys() <= value.keys():
                        raise ValueError("课表缺少必要字段")
                    self._value = _normalize_schedule(value)
                    self._signature = seen
            except FileNotFoundError:
                self._signature = None
                self._value = empty_schedule()
            return deepcopy(self._value)

    def write(self, schedule: Json) -> Json | None:
        value = _normalize_schedule(schedule)
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self._lock:
            temporary = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=self.path.parent, prefix=".schedule-", suffix=".tmp", delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(raw)
                temporary.replace(self.path)
            except OSError:
                return None
            finally:
                if temporary is not None:
                    with suppress(OSError):
                        temporary.unlink(missing_ok=True)
            self._value = value
            self._signature = None
            return deepcopy(value)


def teaching_week(schedule: Json, day: date) -> int | None:
    start = schedule.get("semester_start_monday")
    if not start:
        return None
    number = (day - date.fromisoformat(start)).days // 7 + 1
    return number if 1 <= number <= schedule["max_weeks"] else None


def _in_week(course: Json, week: int) -> bool:
    if not course["start_week"] <= week <= course["end_week"]:
        return False
    kind = course["week_type"]
    if isinstance(kind, list):
        return week in kind
    return kind == "all" or kind == ("odd" if week % 2 else "even")


def courses_for_day(schedule: Json, day: date) -> list[Json]:
    week = teaching_week(schedule, day)
    on_date = [item for item in schedule.get("overrides", []) if item["date"] == day.isoformat()]
    changes = {item["course_id"]: item for item in on_date if item["action"] != "add"}
    rows = [
        {**item, "override_id": item["id"], "override_action": "add"}
        for item in on_date if item["action"] == "add"
    ]
    for course in schedule.get("courses", []):
        if week is None or course["weekday"] != day.isoweekday() or not _in_week(course, week):
            continue
        row = deepcopy(course)
        change = changes.get(course["id"])
        if change is not None:
            action = change["action"]
            row.update(override_id=change["id"], override_action=action)
            if action == "modify":
                row.update({field: change[field] for field in MODIFY_FIELDS if field in change})
            elif action == "cancel":
                row["cancelled"] = True
        rows.append(row)
    return sorted(rows, key=lambda row: (row["start_time"], row["end_time"], row["name"], row["id"]))


def _import_identity(parts: tuple[Any, ...]) -> str:
    return uuid5(NAMESPACE_URL, json.dumps(parts, ensure_ascii=False)).hex


def _assign_import_ids(courses: list[Json], keys: list[tuple[Any, ...]]) -> list[Json]:
    counts: dict[tuple[Any, ...], int] = defaultdict(int)
    normalized = []
    for course, key in zip(courses, keys, strict=True):
        counts[key] += 1
        normalized.append(normalize_course({
            **course, "source": "import", "id": _import_identity((*key, counts[key])),
        }))
    return normalized


def _match_imports(old: list[Json], new: list[Json]) -> dict[str, str]:
    matches: dict[str, str] = {}
    used: set[str] = set()
    # 先用来源生成的稳定 ID，再匹配唯一的课程与排课特征。
    signatures = (
        ("id",),
        ("name", "weekday", "start_time", "end_time", "start_week", "end_week", "week_type"),
        ("name", "weekday", "start_node", "step", "start_week", "end_week"),
        ("name", "weekday", "start_time"),
        ("name", "weekday"),
    )
    for fields in signatures:
        old_groups: dict[str, list[str]] = defaultdict(list)
        new_groups: dict[str, list[str]] = defaultdict(list)
        for course in old:
            if course["id"] not in used:
                old_groups[json.dumps([course[field] for field in fields])].append(course["id"])
        for course in new:
            if course["id"] not in matches:
                new_groups[json.dumps([course[field] for field in fields])].append(course["id"])
        for key, new_ids in new_groups.items():
            old_ids = old_groups.get(key, [])
            if len(new_ids) == len(old_ids) == 1:
                matches[new_ids[0]] = old_ids[0]
                used.add(old_ids[0])
    return matches


def import_schedule(current: Json, incoming: Json, replace_all: bool = False) -> Json:
    value = _normalize_schedule(incoming)
    if replace_all:
        return value
    existing = _normalize_schedule(current)
    old = [course for course in existing["courses"] if course["source"] == "import"]
    manual = [course for course in existing["courses"] if course["source"] == "manual"]
    imported = value["courses"]
    matches = _match_imports(old, imported)
    overrides = existing["overrides"] + value["overrides"]
    occupied = {item["id"] for item in manual + overrides}
    old_by_id = {course["id"]: course for course in old}
    new_by_id: dict[str, Json] = {}
    for course in imported:
        new_id = matches.get(course["id"], course["id"])
        course["id"] = uuid4().hex if new_id in occupied else new_id
        occupied.add(course["id"])
        new_by_id[course["id"]] = course
    for override in existing["overrides"]:
        # 重导更改长期课时间时，补齐与单边时间修改相配的原课时间。
        old_course = old_by_id.get(override.get("course_id", ""))
        new_course = new_by_id.get(override.get("course_id", ""))
        if override["action"] == "modify" and old_course and new_course:
            start = override.get("start_time", new_course["start_time"])
            end = override.get("end_time", new_course["end_time"])
            if start >= end:
                override.setdefault("start_time", old_course["start_time"])
                override.setdefault("end_time", old_course["end_time"])
    value["courses"] = imported + manual
    value["overrides"] = overrides
    value["max_weeks"] = max([value["max_weeks"], *(course["end_week"] for course in manual)])
    return value


def _pick(value: Json, *keys: str, default: Any = None) -> Any:
    return next((value[key] for key in keys if key in value and value[key] is not None), default)


def _wakeup_parts(raw: str) -> tuple[Json, Any, Json, list[Json], list[Json]]:
    decoder = json.JSONDecoder()
    remaining = raw.lstrip()
    parts = []
    while remaining:
        value, end = decoder.raw_decode(remaining)
        parts.append(value)
        remaining = remaining[end:].lstrip()
    if len(parts) == 1 and isinstance(parts[0], list):
        parts = parts[0]
    if len(parts) == 5:
        config, times, meta, bases, details = parts
    elif len(parts) == 1 and isinstance(parts[0], dict):
        obj = parts[0]
        config = _pick(obj, "config", "timeMetadata", "settings", default={})
        meta = _pick(obj, "scheduleMetadata", "schedule", "scheduleInfo", "table", "tableBean", default=obj)
        times = _pick(obj, "timeTable", "timeEntries", "time_table", default=[])
        bases = _pick(obj, "courseBaseList", "courseBaseBeans", "courseBaseBeanList", "courseEntries",
                      "courseBase", "courseBases", "courses", default=[])
        details = _pick(obj, "courseDetailList", "courseDetailBeans", "courseDetailBeanList", "classEntries",
                        "courseDetails", "detailList", "details", default=bases)
    else:
        raise ValueError("WakeUp 文件应为五段 JSON 或一个课表对象")
    return (
        _mapping(config, "WakeUp 配置"), times, _mapping(meta, "WakeUp 课表元信息"),
        _records(bases, "WakeUp 课程基础表"), _records(details, "WakeUp 排课明细"),
    )


def _wakeup_times(times: Any, selected: Any) -> dict[str, dict[str, str]]:
    if isinstance(times, dict):
        entries = [(node, _mapping(slot, "WakeUp 节次时间")) for node, slot in times.items()]
    else:
        entries = list(enumerate(_records(times, "WakeUp 节次时间"), start=1))
    table = {}
    for index, slot in entries:
        table_id = slot.get("timeTable")
        if selected is not None and table_id is not None and _text(table_id) != _text(selected):
            continue
        node = str(_integer(_pick(slot, "node", "id", default=index), "节次"))
        table[node] = _time_range(
            _pick(slot, "startTime", "start_time", "start"), _pick(slot, "endTime", "end_time", "end"),
        )
    return table


def _wakeup_course(detail: Json, base: Json, times: dict[str, dict[str, str]], max_weeks: int) -> Json:
    node = _integer(_pick(detail, "startNode", "start_node", default=1), "开始节次")
    end_node = _pick(detail, "endNode", "end_node", default=node)
    step = _integer(_pick(detail, "step", default=_integer(end_node, "结束节次") - node + 1), "节数")
    week_type = _pick(detail, "weeks", "weekList", "week_type", "weekType", "type", default="all")
    if not isinstance(week_type, (list, tuple)):
        week_type = {"0": "all", "1": "odd", "2": "even"}.get(_text(week_type), week_type)
    week_type = _week_type(week_type)
    first_week = week_type[0] if isinstance(week_type, list) else 1
    final_week = week_type[-1] if isinstance(week_type, list) else max_weeks
    first_slot, final_slot = times.get(str(node), {}), times.get(str(node + step - 1), {})
    return {
        "name": _pick(detail, "courseName", "name", default=_pick(base, "courseName", "name")),
        "weekday": _pick(detail, "day", "weekday"),
        "start_node": node,
        "step": step,
        "start_time": _pick(detail, "startTime", "start_time", default=first_slot.get("start_time")),
        "end_time": _pick(detail, "endTime", "end_time", default=final_slot.get("end_time")),
        "start_week": _pick(detail, "startWeek", "start_week", default=first_week),
        "end_week": _pick(detail, "endWeek", "end_week", default=final_week),
        "week_type": week_type,
        **{field: _pick(detail, field, default=base.get(field)) for field in CLASS_TEXT_FIELDS},
    }


def _parse_wakeup(raw: str) -> Json:
    config, times, meta, bases, details = _wakeup_parts(raw)
    first_day = _date(_pick(meta, "startDate", "semester_start_monday", default=config.get("startDate")),
                      "WakeUp 开学日期")
    max_weeks = _integer(_pick(meta, "maxWeek", "max_weeks", default=DEFAULT_MAX_WEEKS), "最大学周数")
    selected_table = meta.get("timeTable")
    time_table = _wakeup_times(times, selected_table if isinstance(selected_table, (int, str)) else None)
    base_by_id = {_text(_pick(base, "id", "courseId")): base for base in bases}
    courses, keys = [], []
    for index, detail in enumerate(details, start=1):
        try:
            course = _wakeup_course(
                detail, base_by_id.get(_text(_pick(detail, "courseId", "id")), {}), time_table, max_weeks,
            )
            course = normalize_course(course)
        except ValueError as exc:
            raise ValueError(f"WakeUp 第 {index} 条排课无效：{exc}") from exc
        courses.append(course)
        # WakeUp 基础课 ID 可随导出重新编号，排课特征更适合用作重导键。
        keys.append((
            "wakeup", course["name"], course["weekday"], course["start_node"], course["step"],
            course["start_week"], course["end_week"],
            json.dumps(course["week_type"]), course["start_time"], course["end_time"],
            course["room"], course["teacher"],
        ))
    return {
        "semester_start_monday": _monday(first_day).isoformat(),
        "max_weeks": max_weeks,
        "time_table": time_table,
        "courses": _assign_import_ids(courses, keys),
        "overrides": [],
    }


IcsProperties = dict[str, list[tuple[str, dict[str, str]]]]


def _ics_events(raw: str) -> Iterator[IcsProperties]:
    # iCalendar 折行去掉换行及后一行的第一个空格或 Tab。
    lines = re.sub(r"\r?\n[ \t]", "", raw).splitlines()
    depth = 0
    properties: IcsProperties = defaultdict(list)
    for line in lines:
        if line.upper() == "BEGIN:VEVENT":
            properties = defaultdict(list)
            depth = 1
        elif depth and line.upper() == "END:VEVENT":
            yield properties
            depth = 0
        elif depth and line.upper().startswith(("BEGIN:", "END:")):
            depth += 1 if line.upper().startswith("BEGIN:") else -1
        elif depth == 1 and (match := re.fullmatch(r'((?:"[^"]*"|[^":])+):(.*)', line)):
            header, value = match.groups()
            name, *options = header.split(";")
            parameters = {key.upper(): parameter.strip('"')
                          for option in options
                          for key, _, parameter in [option.partition("=")]}
            properties[name.upper()].append((value, parameters))
    if depth:
        raise ValueError("ICS 文件内的 VEVENT 未结束")


def _ics_text(event: IcsProperties, key: str) -> str:
    values = event.get(key)
    if not values:
        return ""
    return re.sub(
        r"\\([nN,;\\])", lambda match: "\n" if match[1].lower() == "n" else match[1], values[0][0],
    )


def _ics_datetime(value: str, parameters: dict[str, str], default_zone: tzinfo) -> datetime:
    tzid = parameters.get("TZID", "")
    if value.endswith("Z"):
        zone = timezone.utc
        value = value[:-1]
    elif tzid in ("Asia/Shanghai", "China Standard Time", "PRC"):
        zone = BEIJING
    elif tzid:
        try:
            zone = ZoneInfo(tzid)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"ICS 时区无法识别：{tzid}") from exc
    else:
        zone = default_zone
    formats = {13: "%Y%m%dT%H%M", 15: "%Y%m%dT%H%M%S"}
    if (fmt := formats.get(len(value))) is None:
        raise ValueError(f"ICS 日期时间格式无效：{value}")
    return datetime.strptime(value, fmt).replace(tzinfo=zone)


def _ics_starts(event: IcsProperties, start: datetime, default_end: date) -> Iterator[datetime]:
    rules = event.get("RRULE")
    if not rules:
        yield start
        return
    rule = dict(part.split("=", 1) for part in rules[0][0].upper().split(";"))
    if rule.get("FREQ") != "WEEKLY" or set(rule) - {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "WKST"}:
        raise ValueError("ICS 课表仅支持基础每周重复规则")
    interval = _integer(rule.get("INTERVAL", 1), "ICS 重复间隔")
    count = _integer(rule["COUNT"], "ICS 重复次数") if "COUNT" in rule else None
    until = rule.get("UNTIL")
    if until and len(until) != 8:
        until_time = _ics_datetime(until, {}, start.tzinfo or BEIJING)
        final_day = until_time.astimezone(start.tzinfo).date()
    else:
        until_time = None
        final_day = (
            date.fromisoformat(until) if until else date.max if count is not None else default_end
        )
    week_start = WEEKDAYS.get(rule.get("WKST", "MO"))
    days = set(rule["BYDAY"].split(",")) if "BYDAY" in rule else set()
    if week_start is None or days - WEEKDAYS.keys():
        raise ValueError("ICS 重复规则的星期格式无效")
    weekdays = {WEEKDAYS[entry] for entry in days} or {start.weekday()}
    offsets = sorted((weekday - week_start) % 7 for weekday in weekdays | {start.weekday()})
    start_date = start.date()
    anchor = start_date.toordinal() - (start.weekday() - week_start) % 7
    seen = 0
    for beginning in range(anchor, final_day.toordinal() + 1, interval * 7):
        for offset in offsets:
            ordinal = beginning + offset
            if ordinal < start_date.toordinal():
                continue
            if ordinal > final_day.toordinal():
                return
            occurrence = datetime.combine(date.fromordinal(ordinal), start.timetz())
            if until_time is not None and occurrence > until_time:
                return
            # 某些日历的 DTSTART 与 BYDAY 不一致，额外这一天只保留起始场。
            if occurrence != start and occurrence.weekday() not in weekdays:
                continue
            yield occurrence
            seen += 1
            if seen == count:
                return


def _week_pattern(weeks: list[int]) -> str | list[int]:
    if weeks == list(range(weeks[0], weeks[-1] + 1)):
        return "all"
    if weeks == list(range(weeks[0], weeks[-1] + 1, 2)):
        return "odd" if weeks[0] % 2 else "even"
    return weeks


def _parse_ics(raw: str) -> Json:
    timed_events = []
    for event in _ics_events(raw):
        starts = event.get("DTSTART")
        if not starts or len(starts[0][0]) == 8 or _ics_text(event, "STATUS").upper() == "CANCELLED":
            continue
        ends = event.get("DTEND")
        if not ends:
            raise ValueError("ICS 的定时事件须包含 DTEND")
        if "RECURRENCE-ID" in event or "RDATE" in event:
            raise ValueError("ICS 课程包含未支持的重复日期扩展")
        start = _ics_datetime(*starts[0], BEIJING)
        end = _ics_datetime(*ends[0], start.tzinfo or BEIJING)
        duration = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
        if duration <= timedelta(0):
            raise ValueError("ICS 上课结束时间须晚于开始时间")
        timed_events.append((event, start, duration))
    if not timed_events:
        raise ValueError("ICS 文件未识别到定时课程")

    local_dates = [start.astimezone(BEIJING).date() for _, start, _ in timed_events]
    first_monday = _monday(min(local_dates))
    default_end = max(first_monday + timedelta(weeks=DEFAULT_MAX_WEEKS, days=-1), max(local_dates))
    courses, keys = [], []
    for event, start, duration in timed_events:
        excluded = {
            _ics_datetime(item, opts, start.tzinfo or BEIJING).astimezone(timezone.utc)
            for value, opts in event.get("EXDATE", []) for item in value.split(",")
        }
        groups: dict[tuple[int, str, str], set[int]] = defaultdict(set)
        for occurrence in _ics_starts(event, start, default_end):
            instant = occurrence.astimezone(timezone.utc)
            if instant in excluded:
                continue
            local = instant.astimezone(BEIJING)
            local_end = (instant + duration).astimezone(BEIJING)
            if local.date() != local_end.date():
                raise ValueError("ICS 跨日事件无法表示为一节课")
            class_time = (local.isoweekday(), local.strftime("%H:%M"), local_end.strftime("%H:%M"))
            groups[class_time].add((local.date() - first_monday).days // 7 + 1)
        uid = _ics_text(event, "UID")
        name = _ics_text(event, "SUMMARY")
        for (weekday, start_time, end_time), week_set in groups.items():
            weeks = sorted(week_set)
            courses.append({
                "name": name, "weekday": weekday, "start_time": start_time, "end_time": end_time,
                "room": _ics_text(event, "LOCATION"), "note": _ics_text(event, "DESCRIPTION"),
                "start_week": weeks[0], "end_week": weeks[-1], "week_type": _week_pattern(weeks),
            })
            keys.append(("ics", uid, weekday) if uid else ("ics", name, weekday, start_time, end_time, *weeks))
    if not courses:
        raise ValueError("ICS 文件未包含有效的上课日期")
    return {
        "semester_start_monday": first_monday.isoformat(),
        "max_weeks": max(course["end_week"] for course in courses),
        "time_table": {},
        "courses": _assign_import_ids(courses, keys),
        "overrides": [],
    }


def parse_schedule(path: Path) -> Json:
    extension = path.suffix.lower()
    if extension not in (".wakeup_schedule", ".json", ".ics"):
        raise ValueError("请选择 WakeUp 课表文件或 ICS 文件")
    raw = path.read_text(encoding="utf-8-sig")
    return _parse_ics(raw) if extension == ".ics" else _parse_wakeup(raw)
