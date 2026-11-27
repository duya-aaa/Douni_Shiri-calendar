"""桌面和助手共用的本地工作台，保留页面使用的请求与响应结构。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from time import monotonic, sleep, time as unix_time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from agent_chat_assist.candidate_policy import eligible_new_candidate
from verification_policy import is_verification_notice

Data = dict[str, Any]
_ZONE = timezone(timedelta(hours=8))
_MAX_DEADLINE = 253402300799
_SLOT = re.compile(r"\d{4}-\d{2}-\d{2}-(?:daily|am|pm|email)")
_BATCH = re.compile(r"\d{4}-\d{2}-\d{2}-\d{4}")
_BATCH_TIMES = ("08:00", "11:00", "17:00", "21:35")
_RETRY_AFTER = 300
_OPEN = ("pending", "doing")
_REVIEW = ("pending", "deferred")
_NOTICE_FIELDS = ("title", "detail", "action", "time", "deadline", "sources")
_ERROR_CODES = {"model_failed", "model_timeout", "model_invalid", "model_not_configured",
                "network_error", "item_changed", "source_changed"}
_SOURCE_ERRORS = {
    "qq": ("collection_incomplete", "history_incomplete"),
    "wechat": ("collection_incomplete", "wechat_offline", "wechat_disconnected", "wechat_read_failed",
               "wechat_read_timeout", "wechat_probe_unavailable", "history_incomplete"),
    "email": ("email_collection_failed", "history_incomplete", "collection_incomplete"),
    "batch": ("batch_failed", "interrupted_results_recovered"),
    "generation_queue": ("generation_failed", "generation_batch_failed", *_ERROR_CODES),
}
_ABNORMAL = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:Error|Exception)\b|失败|异常|错误|超时|中断|未完成|"
                       r"不可用|不足|缺失|待核查|待确认|未确认|尚未|离线|partial|error|failed|timeout|missing|gap", re.I)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, origin TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL, detail TEXT NOT NULL, sources TEXT NOT NULL,
    deadline INTEGER, start_day TEXT, color TEXT,
    status TEXT NOT NULL DEFAULT 'pending', snooze_until INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT NOT NULL UNIQUE,
    source_key TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
    sources TEXT NOT NULL, snapshot TEXT NOT NULL, new_deadline INTEGER,
    old_deadline INTEGER, target_task INTEGER, task_version INTEGER,
    needs_review INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL,
    source_item_id TEXT, source_item_revision INTEGER,
    status TEXT NOT NULL DEFAULT 'pending', version INTEGER NOT NULL DEFAULT 0,
    result_task INTEGER
);
CREATE INDEX IF NOT EXISTS candidates_source ON candidates(source_key, id);
CREATE INDEX IF NOT EXISTS candidates_item ON candidates(source_item_id);
CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, signature TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports (
    slot TEXT PRIMARY KEY, payload_hash TEXT NOT NULL, payload TEXT NOT NULL,
    window_end INTEGER NOT NULL, synced_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS supplements (
    slot TEXT NOT NULL, payload_hash TEXT NOT NULL, payload TEXT NOT NULL, synced_at INTEGER NOT NULL,
    PRIMARY KEY(slot, payload_hash)
);
CREATE TABLE IF NOT EXISTS observations (source_key TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY, scheduled_at INTEGER NOT NULL, payload_hash TEXT NOT NULL,
    payload TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS live_items (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload_hash TEXT NOT NULL,
    payload TEXT NOT NULL, report_key TEXT NOT NULL, source_key TEXT NOT NULL, updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS live_items_report_key ON live_items(report_key);
CREATE TABLE IF NOT EXISTS generation_requests (
    id TEXT PRIMARY KEY, source_key TEXT NOT NULL, source_version TEXT NOT NULL,
    reference TEXT NOT NULL, notice_title TEXT NOT NULL, status TEXT NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    candidate_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', last_batch TEXT
);
"""


class LocalStoreError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: Any) -> str:
    return sha256(_json(value).encode("utf-8")).hexdigest()


def _object(value: Any) -> Data:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[Data]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _lines(value: Any, limit: int) -> list[str]:
    return [line[:limit] for line in value if isinstance(line, str)][:100] if isinstance(value, list) else []


def _sources(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [value]
    if not isinstance(value, list):
        return []
    return sorted({part.strip()[:300] for item in value if isinstance(item, str)
                   for part in item.split("、") if part.strip()})[:100]


def _notice(raw: Data) -> Data:
    result = {key: str(raw.get(key) or "")[:limit] for key, limit in (
        ("title", 1000), ("action", 4000), ("time", 200), ("deadline", 200), ("received", 200))}
    result["title"] = result["title"] or str(raw.get("subject") or "")[:1000]
    result["detail"] = str(raw.get("detail") or raw.get("summary") or "")[:16000]
    result["sources"] = _sources(raw.get("sources"))
    if "deadline_ts" in raw:
        value = raw["deadline_ts"]
        result["deadline_ts"] = value if type(value) is int and 0 <= value <= _MAX_DEADLINE else None
    if raw.get("deadline_needs_review") is True:
        result["deadline_needs_review"] = True
    return result


def _notice_key(notice: Data, kind: str) -> str:
    return _hash([kind, re.sub(r"\s+", "", notice["title"]), notice["sources"]])


def _task_notice(notice: Data, kind: str | None = None) -> Data:
    action, detail = notice["action"].strip(), notice["detail"].strip()
    if action and action not in detail:
        detail = "\n".join(filter(None, (detail, action)))
    sources = notice["sources"]
    if kind:
        prefix = "邮件" if kind == "email_items" else "群聊"
        sources = [f"{prefix}·{source}" for source in sources] or [prefix]
    return {**notice, "detail": detail, "sources": sources}


def _when(value: Any) -> int | None:
    if type(value) is int:
        return value if 0 <= value <= _MAX_DEADLINE else None
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return int((stamp if stamp.tzinfo else stamp.replace(tzinfo=_ZONE)).timestamp())
    except (OverflowError, ValueError, OSError):
        return None


def _explicit_deadline(value: str) -> int | None:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})", value):
        return None
    stamp = _when(value)
    return stamp if stamp is not None and 0 <= stamp <= _MAX_DEADLINE else None


def _end_day(value: int | None) -> str | None:
    if value is None:
        return None
    try:
        return (date(1970, 1, 1) + timedelta(days=(value + 8 * 3600) // 86400)).isoformat()
    except OverflowError:
        return None


def _date(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise LocalStoreError(400, "invalid_calendar_date", "日期需为有效的 YYYY-MM-DD")


def _calendar_deadline(day: str | None) -> int | None:
    if not day:
        return None
    deadline = datetime.combine(date.fromisoformat(day), time(23, 59, 59), _ZONE)
    return (deadline - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(seconds=1)


def _task_fields(body: Data, *, calendar: bool, require_dates: bool = False) -> Data:
    title = body.get("title")
    limit = 4000 if calendar else 1000
    if not isinstance(title, str) or not title.strip() or len(title) > limit:
        raise LocalStoreError(400, "invalid_title", f"任务标题需为 1 到 {limit} 字")
    detail = body.get("detail") if calendar else ""
    if detail is None:
        detail = ""
    if not isinstance(detail, str) or len(detail) > 20000:
        raise LocalStoreError(400, "invalid_detail", "任务备注最多 20000 字")
    start, end = (_date(body.get(key)) for key in ("start_day", "end_day")) if calendar else (None, None)
    if (require_dates and not (start and end)) or (start and (not end or start > end)):
        raise LocalStoreError(400, "invalid_calendar_range", "日历任务起止日期无效")
    color = body.get("color") if calendar else None
    if color is not None and (not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color)):
        raise LocalStoreError(400, "invalid_color", "颜色需为 #RRGGBB")
    return {"title": title.strip(), "detail": detail, "start_day": start,
            "end_day": end, "color": color.upper() if color else None}


def _version(body: Data) -> int:
    version = body.get("version")
    if type(version) is not int or version < 0:
        raise LocalStoreError(400, "invalid_number", "版本号无效")
    return version


def _settings(db: sqlite3.Connection, name: str) -> Any:
    row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else None


def _set(db: sqlite3.Connection, name: str, value: Any) -> None:
    db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, _json(value)))


def _page(query: dict[str, list[str]], default: int) -> tuple[int, int]:
    values = [query.get(key, [str(fallback)])[0] for key, fallback in (("page", 1), ("limit", default))]
    if any(not re.fullmatch(r"[0-9]{1,16}", value) or int(value) < 1 for value in values):
        raise LocalStoreError(400, "invalid_number", "页码或数量无效")
    return int(values[0]), min(100, int(values[1]))


def _paged(db: sqlite3.Connection, table: str, where: str, args: tuple[Any, ...],
           order: str, page: int, limit: int) -> Data:
    total = db.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    items = db.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                       (*args, limit, (page - 1) * limit)).fetchall()
    return {"items": items, "total": total, "page": page, "pages": pages}


def _public_task(row: sqlite3.Row) -> Data:
    return {**dict(row), "sources": json.loads(row["sources"]), "end_day": _end_day(row["deadline"])}


def _task(db: sqlite3.Connection, task_id: int) -> Data:
    row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise LocalStoreError(404, "not_found", "任务不存在")
    return _public_task(row)


def _candidate(db: sqlite3.Connection, row: sqlite3.Row) -> Data:
    current = db.execute("SELECT * FROM tasks WHERE id=?", (row["target_task"],)).fetchone() if row["target_task"] else None
    item = db.execute("SELECT revision FROM live_items WHERE id=?", (row["source_item_id"],)).fetchone() if row["source_item_id"] else None
    conflict = bool(row["source_item_id"] and (item is None or item[0] != row["source_item_revision"]))
    conflict |= bool(row["target_task"] and (current is None or current["version"] != row["task_version"]
                     or current["deadline"] != row["old_deadline"] or current["status"] not in _OPEN))
    result = {"candidate": {**dict(row), "sources": json.loads(row["sources"]), "snapshot": json.loads(row["snapshot"]),
                           "needs_review": bool(row["needs_review"]), "conflict": conflict}}
    if row["target_task"]:
        result["current_task"] = _public_task(current) if current else None
    return result


def _candidate_by_id(db: sqlite3.Connection, candidate_id: int) -> Data:
    row = db.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
    if row is None:
        raise LocalStoreError(404, "not_found", "待确认事项不存在")
    return _candidate(db, row)


def _task_filter(view: str, now: int) -> tuple[str, tuple[int, ...]]:
    if view == "active":
        return "status IN ('pending','doing') AND snooze_until<=? AND (deadline IS NULL OR deadline>=?)", (now, now)
    if view == "overdue":
        return "status IN ('pending','doing') AND deadline<?", (now,)
    if view == "all":
        return "1", ()
    raise LocalStoreError(400, "invalid_view", "未知任务列表")


def _monitor_source(raw: Data) -> Data:
    name = str(raw.get("name") or "")
    prefix = name.split(":", 1)[0]
    model = name in {"model:chat", "model:email"}
    codes = _SOURCE_ERRORS.get(prefix, ("model_failed", *_ERROR_CODES) if model else ())
    status = raw.get("status")
    status = status if status in ("ok", "pending", "failed", "unknown") else "unknown"
    error = raw.get("error")
    if error not in codes:
        error = (codes[0] if codes else "collection_incomplete") if status == "failed" else ""
    return {"name": name if model or re.fullmatch(r"email:(?:default|\d{1,2})", name) else prefix if codes else "unknown",
            "status": status, "error": error, "collected_at": _when(raw.get("collected_at")),
            "checked_at": _when(raw.get("checked_at")),
            "pending_count": max(0, raw["pending_count"]) if type(raw.get("pending_count")) is int else 0}


def _project_report(raw: Data) -> Data:
    slot = raw.get("slot")
    if not isinstance(slot, str) or not _SLOT.fullmatch(slot):
        raise LocalStoreError(400, "invalid_report", "报告窗口编号无效")
    _date(slot[:10])
    start, end = (_when(raw.get(key)) for key in ("window_start", "window_end"))
    if start is None or end is None or start >= end:
        raise LocalStoreError(400, "invalid_report", "报告时间无效")
    digest = _object(raw.get("digest"))
    mail = _object(raw.get("email"))
    overview = [{"name": str(row.get("name") or "")[:300], "count": row.get("count", 0),
                 "summary": str(row.get("summary") or "")[:2000], "status": str(row.get("status") or "")[:100]}
                for row in _rows(raw.get("source_overview"))]
    if not overview:
        for group in _rows(raw.get("groups")):
            analysis = _object(group.get("analysis"))
            overview.append({"name": group.get("name", ""), "count": group.get("count", 0),
                             "summary": analysis.get("summary", ""), "status":
                             "待核查" if "excerpt" in analysis or analysis.get("error_type") else "已汇总"})
    partial = _lines(raw.get("partial_reasons"), 500)
    if not partial and raw.get("complete") is False:
        partial = [f"{row.get('name', '')}：{row.get('status', '')}"[:500] for row in _rows(raw.get("channels"))
                   if row.get("status") not in ("成功", "未启用", "本地读取正常")]
    weather = _object(raw.get("weather"))
    return {"slot": slot, "window_start": raw["window_start"], "window_end": raw["window_end"],
            "channel": "email" if slot.endswith("-email") else "chat", "complete": bool(raw.get("complete")) and not partial,
            "partial_reasons": partial[:100], "maintenance_lines": _lines(raw.get("maintenance_lines"), 2000),
            "weather": {key: weather[key] for key in ("status", "date", "condition", "low", "high", "location", "period", "source")
                        if isinstance(weather.get(key), (str, int, float))},
            "summary": str(raw.get("summary") or digest.get("summary") or "")[:2000],
            "notices": [_notice(row) for row in _rows(raw.get("notices", digest.get("notices")))[:500]],
            "email_items": [_notice(row) for row in _rows(raw.get("email_items"))[:500]],
            "source_overview": overview[:200], "mail_overview": _object(raw.get("mail_overview")) or {
                "status": mail.get("status", raw.get("status", "")), "normal_count": len(_rows(mail.get("normal", raw.get("normal")))),
                "ads": mail.get("ads", raw.get("ads", 0)), "pending_count": mail.get("pending_count", raw.get("pending_count", 0))}}


def _item(raw: Data) -> Data:
    item_id, revision = raw.get("id"), raw.get("revision")
    evidence = _rows(raw.get("evidence"))
    notice = _notice(_object(raw.get("notice")))
    if (not isinstance(item_id, str) or not re.fullmatch(r"[A-Za-z0-9:._-]{1,200}", item_id)
            or type(revision) is not int or not 1 <= revision <= 2**53 - 1
            or not notice["title"].strip() or not 1 <= len(evidence) <= 100):
        raise LocalStoreError(400, "invalid_item", "事项需要稳定标识、正整数版本及原始依据")
    if any(not isinstance(e.get("id"), str) or not e["id"].strip() or len(e["id"]) > 300 for e in evidence):
        raise LocalStoreError(400, "invalid_evidence", "依据需要稳定原消息标识")
    deadline = raw.get("deadline")
    if deadline is not None and (type(deadline) is not int or not 0 <= deadline <= _MAX_DEADLINE):
        raise LocalStoreError(400, "invalid_deadline", "截止日期超出支持范围")
    duplicates = raw.get("possible_duplicate_of")
    duplicates = sorted({value[:200] for value in duplicates if isinstance(value, str)})[:100] if isinstance(duplicates, list) else []
    return {"id": item_id, "revision": revision, "notice": notice, "deadline": deadline,
            "evidence": [{"id": e["id"], "text": str(e.get("text") or "")[:16000],
                          "received_at": _when(e.get("received_at"))} for e in evidence],
            "needs_review": bool(raw.get("needs_review")), "is_backfill": bool(raw.get("is_backfill")),
            "possible_duplicate_of": duplicates}


def _item_kind(item: Data) -> str:
    return "email_items" if any(e["id"].startswith("email:") for e in item["evidence"]) else "notices"


class LocalStore:
    def __init__(self, data_dir: Path, *, batch_times: tuple[str, ...] | None = None) -> None:
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "shiri.sqlite3"
        self.batch_times = tuple(sorted(set(_BATCH_TIMES if batch_times is None else batch_times)))
        if any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", entry) for entry in self.batch_times):
            raise LocalStoreError(400, "batch_configuration", "批次时间需为 HH:MM")
        deadline = monotonic() + 10
        while True:
            try:
                with closing(sqlite3.connect(self.path, timeout=max(0, deadline - monotonic()))) as db:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.executescript(_SCHEMA)
                break
            except sqlite3.OperationalError as exc:
                # 首次从回滚日志切换到 WAL 时，SQLite 可能直接返回 BUSY。
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or monotonic() >= deadline:
                    raise
                sleep(0.03)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        # 各线程和各进程独立连接。写操作在读取版本号前取得写锁。
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def request(self, method: str, path: str, payload: Data | None = None) -> Data:
        """在同一进程中读取或修改工作台。"""
        url = urlsplit(path)
        query = parse_qs(url.query, keep_blank_values=True)
        route = url.path
        method = method.upper()
        if method == "GET":
            with self._transaction() as db:
                return self._read(db, route, query)
        if method == "POST":
            if not isinstance(payload, dict):
                raise LocalStoreError(400, "invalid_input", "请求数据需为对象")
            with self._transaction(write=True) as db:
                return self._write(db, route, payload)
        raise LocalStoreError(405, "method", "请求方法不支持")

    def _read(self, db: sqlite3.Connection, route: str, query: dict[str, list[str]]) -> Data:
        if route == "/api/overview":
            return self._overview(db)
        if route == "/api/tasks":
            where, args = _task_filter(query.get("view", ["active"])[0], int(unix_time()))
            result = _paged(db, "tasks", where, args, "deadline IS NULL,deadline,id", *_page(query, 5))
            result["items"] = [_public_task(row) for row in result["items"]]
            return result
        if route == "/api/candidates":
            result = _paged(db, "candidates", "status IN ('pending','deferred')", (), "id DESC", *_page(query, 5))
            result["items"] = [_candidate(db, row)["candidate"] for row in result["items"]]
            return result
        if route == "/api/generation-requests":
            result = _paged(db, "generation_requests", "1", (), "created_at DESC,rowid DESC", *_page(query, 20))
            result["items"] = [self._public_request(row) for row in result["items"]]
            return result
        if route == "/api/items":
            return self._items(db, *_page(query, 20))
        if route == "/api/reports":
            return self._reports(db, _page(query, 20)[1])
        if match := re.fullmatch(r"/api/(tasks|candidates)/([0-9]{1,18})", route):
            bucket, key = match.groups()
            return {"task": _task(db, int(key))} if bucket == "tasks" else _candidate_by_id(db, int(key))
        if match := re.fullmatch(r"/api/reports/([^/]+)", route):
            return self._report(db, unquote(match[1]))
        raise LocalStoreError(404, "not_found", "接口不存在")

    def _write(self, db: sqlite3.Connection, route: str, body: Data) -> Data:
        if route == "/api/notice-task":
            return self._enqueue(db, body)
        match = re.fullmatch(r"/api/(tasks|candidates)/([0-9]{1,18})", route)
        if route not in {"/api/tasks", "/api/calendar-tasks"} and not match:
            raise LocalStoreError(404, "not_found", "接口不存在")
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,160}", request_id):
            raise LocalStoreError(400, "invalid_request_id", "请提供唯一请求编号")
        signature = _hash([route, body])
        previous = db.execute("SELECT signature,result FROM requests WHERE id=?", (request_id,)).fetchone()
        if previous:
            if previous["signature"] != signature:
                raise LocalStoreError(409, "request_conflict", "请求编号已用于其他操作")
            memo = json.loads(previous["result"])
            if "candidate_id" in memo:
                result = _candidate_by_id(db, memo["candidate_id"])
                if task_id := result["candidate"]["result_task"]:
                    result["task"] = _task(db, task_id)
                return result
            if "task_id" in memo:
                return {"task": _task(db, memo["task_id"])}
            return memo
        if match:
            bucket, key = match.groups()
            result = self._change_task(db, int(key), body) if bucket == "tasks" else self._change_candidate(db, int(key), body)
        else:
            calendar = route == "/api/calendar-tasks"
            fields = _task_fields(body, calendar=calendar, require_dates=calendar)
            result = {"task": self._insert_task(db, f"manual:{request_id}", fields["title"], fields["detail"],
                      ["桌面日历" if calendar else "手动记录"], _calendar_deadline(fields["end_day"]),
                      fields["start_day"], fields["color"])}
        if "candidate" in result:
            memo = {"candidate_id": result["candidate"]["id"]}
        elif result.get("deleted"):
            memo = result
        else:
            memo = {"task_id": result["task"]["id"]}
        db.execute("INSERT INTO requests VALUES (?,?,?)", (request_id, signature, _json(memo)))
        return result

    @staticmethod
    def _insert_task(db: sqlite3.Connection, origin: str, title: str, detail: str, sources: list[str],
                     deadline: int | None, start_day: str | None = None, color: str | None = None) -> Data:
        cursor = db.execute("INSERT INTO tasks(origin,title,detail,sources,deadline,start_day,color) VALUES (?,?,?,?,?,?,?)",
                            (origin, title, detail, _json(sources), deadline, start_day, color))
        return _task(db, int(cursor.lastrowid))

    def _change_task(self, db: sqlite3.Connection, task_id: int, body: Data) -> Data:
        current = _task(db, task_id)
        if current["version"] != _version(body):
            raise LocalStoreError(409, "version_conflict", "任务已变化，请刷新后重新核查")
        op = body.get("op")
        changes: Data
        if op == "delete":
            db.execute("""UPDATE candidates SET status='superseded',version=version+1 WHERE target_task=?
                       AND status IN ('pending','deferred')""", (task_id,))
            db.execute("UPDATE candidates SET result_task=NULL,version=version+1 WHERE result_task=?", (task_id,))
            db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            return {"deleted": True, "id": task_id,
                    "task": {"id": task_id, "status": "deleted", "version": current["version"] + 1}}
        if op == "edit_calendar":
            changes = _task_fields(body, calendar=True)
            end = changes.pop("end_day")
            changes["deadline"] = current["deadline"] if end == current["end_day"] else _calendar_deadline(end)
        elif op == "deadline":
            deadline = body.get("deadline")
            if deadline is not None and (type(deadline) is not int or not 0 <= deadline <= _MAX_DEADLINE):
                raise LocalStoreError(400, "invalid_deadline", "截止日期超出支持范围")
            changes = self._deadline_change(current, deadline)
        elif op == "snooze":
            if current["status"] not in _OPEN:
                raise LocalStoreError(409, "version_conflict", "当前状态不能暂缓")
            changes = {"snooze_until": int(unix_time()) + 86400}
        elif op in (*_OPEN, "done", "cancelled"):
            changes = {"status": op, "snooze_until": 0}
        else:
            raise LocalStoreError(400, "invalid_operation", "未知任务操作")
        self._update_task(db, task_id, changes)
        return {"task": _task(db, task_id)}

    @staticmethod
    def _deadline_change(current: Data, deadline: int | None) -> Data:
        end = _end_day(deadline)
        start = current["start_day"]
        return {"deadline": deadline, "start_day": start if start and end and start <= end else None}

    @staticmethod
    def _update_task(db: sqlite3.Connection, task_id: int, changes: Data) -> None:
        fields = ",".join(f"{name}=?" for name in changes)
        db.execute(f"UPDATE tasks SET {fields},version=version+1 WHERE id=?", (*changes.values(), task_id))

    def _change_candidate(self, db: sqlite3.Connection, candidate_id: int, body: Data) -> Data:
        op = body.get("op")
        transitions = {"accept": "accepted", "ignore": "ignored", "later": "deferred"}
        if not isinstance(op, str) or op not in transitions:
            raise LocalStoreError(400, "invalid_operation", "未知待确认操作")
        current = _candidate_by_id(db, candidate_id)["candidate"]
        if (current["version"] != _version(body) or current["status"] not in _REVIEW
                or (op == "accept" and current["conflict"])):
            raise LocalStoreError(409, "version_conflict", "建议或关联任务已变化，请刷新后重新核查")
        task = None
        if op == "accept":
            if target := current["target_task"]:
                changes = self._deadline_change(_task(db, target), current["new_deadline"])
                if current["snapshot"].get("update_task_content"):
                    changes.update(title=current["title"], detail=current["detail"], sources=_json(current["sources"]))
                self._update_task(db, target, changes)
                task = _task(db, target)
            else:
                task = self._insert_task(db, f"candidate:{candidate_id}", current["title"], current["detail"],
                                         current["sources"], current["new_deadline"])
        db.execute("UPDATE candidates SET status=?,version=version+1,result_task=? WHERE id=?",
                   (transitions[op], task["id"] if task else None, candidate_id))
        result = _candidate_by_id(db, candidate_id)
        if task:
            result["task"] = task
        return result

    def publish_monitor(self, sources: list[Data]) -> None:
        """记录助手的近期采集与模型状态，保留其它助手发布的来源。"""
        with self._transaction(write=True) as db:
            current = _settings(db, "monitor_sources") or {}
            now = int(unix_time())
            for raw in sources:
                state = _monitor_source(raw)
                name = state["name"]
                if name == "unknown":
                    continue
                state["checked_at"] = state["checked_at"] or now
                previous = current.get(name, {})
                if state["checked_at"] >= (previous.get("checked_at") or 0):
                    state["collected_at"] = state["collected_at"] or previous.get("collected_at")
                    current[name] = state
            _set(db, "monitor_sources", current)

    @staticmethod
    def _publication(db: sqlite3.Connection, now: int, collected: int | None) -> None:
        _set(db, "last_sync_at", now)
        previous = _settings(db, "last_collected_at")
        if collected is not None and (previous is None or collected > previous):
            _set(db, "last_collected_at", collected)

    @staticmethod
    def _overview(db: sqlite3.Connection) -> Data:
        def count(table: str, condition: str, parameters: tuple[Any, ...] = ()) -> int:
            return db.execute(f"SELECT count(*) FROM {table} WHERE {condition}", parameters).fetchone()[0]

        latest = db.execute("SELECT slot FROM reports ORDER BY window_end DESC,slot DESC LIMIT 1").fetchone()
        now = int(unix_time())
        return {"last_sync_at": _settings(db, "last_sync_at"), "last_collected_at": _settings(db, "last_collected_at"),
                "latest_slot": latest[0] if latest else None, "timezone": "Asia/Shanghai",
                "sources": list((_settings(db, "monitor_sources") or {}).values()),
                "counts": {"pending_candidates": count("candidates", "status IN ('pending','deferred')"),
                           "active_tasks": count("tasks", *_task_filter("active", now)),
                           "overdue_tasks": count("tasks", *_task_filter("overdue", now)),
                           "generation_pending": count("generation_requests", "status IN ('queued','processing','failed')")},
                "notifications": {"enabled": False, "attempts_today": 0, "quota_limit": 0, "sent_today": 0, "recent": []}}

    @staticmethod
    def _reports(db: sqlite3.Connection, limit: int) -> Data:
        rows = db.execute("SELECT payload,window_end FROM reports ORDER BY window_end DESC,slot DESC LIMIT ?", (limit,))
        items, diagnostics = [], []
        for row in rows:
            report = json.loads(row["payload"])
            items.append(report)
            issue = {"slot": report["slot"], "occurred_at": row["window_end"]}
            if not report["complete"] or report["partial_reasons"]:
                diagnostics.append({**issue, "error_code": "report_incomplete"})
            if any(_ABNORMAL.search(line) and not re.match(r"无异常|未发现异常|仅汇总|图片、语音|排查日志|生成时历史记录", line)
                   for line in report["maintenance_lines"]):
                diagnostics.append({**issue, "error_code": "report_maintenance"})
        return {"items": items, "diagnostics": diagnostics}

    @staticmethod
    def _report(db: sqlite3.Connection, slot: str) -> Data:
        row = db.execute("SELECT payload,payload_hash FROM reports WHERE slot=?", (slot,)).fetchone()
        if row is None:
            raise LocalStoreError(404, "not_found", "日报不存在")
        supplements = db.execute("SELECT payload,payload_hash,synced_at FROM supplements WHERE slot=? ORDER BY synced_at,rowid", (slot,))
        return {"report": json.loads(row["payload"]), "report_hash": row["payload_hash"],
                "supplements": [{**dict(extra), "payload": json.loads(extra["payload"])} for extra in supplements]}

    def publish_report(self, report: Data) -> Data:
        """发布日报，保留同一时段的首版及新增补充。"""
        value = _project_report(report)
        signature, slot = _hash(value), value["slot"]
        now = int(unix_time())
        collected = _when(value["window_end"])
        assert collected is not None  # 日报投影已验证窗口边界。
        with self._transaction(write=True) as db:
            previous = db.execute("SELECT payload_hash FROM reports WHERE slot=?", (slot,)).fetchone()
            if previous and previous[0] == signature:
                return {"ok": True, "slot": slot, "report_hash": signature, "duplicate": True}
            if previous:
                saved = db.execute("INSERT OR IGNORE INTO supplements VALUES (?,?,?,?)", (slot, signature, _json(value), now))
                if not saved.rowcount:
                    return {"ok": True, "slot": slot, "report_hash": signature, "duplicate": True}
            else:
                db.execute("INSERT INTO reports VALUES (?,?,?,?,?)", (slot, signature, _json(value), collected, now))
            self._publication(db, now, collected)
            if not report.get("items_managed"):
                for kind in ("notices", "email_items"):
                    if kind == "email_items" and report.get("email_candidates_managed"):
                        continue
                    for notice in value[kind]:
                        self._observe_notice(db, notice, kind, slot, collected, now)
        return {"ok": True, "slot": slot, "report_hash": signature, "duplicate": False}

    @staticmethod
    def _linked_tasks(db: sqlite3.Connection, source_key: str) -> list[Data]:
        return [_public_task(row) for row in db.execute("""SELECT DISTINCT t.* FROM tasks t JOIN candidates c ON t.id=c.result_task
                    WHERE c.source_key=? AND c.status='accepted'""", (source_key,))]

    @staticmethod
    def _save_candidate(db: sqlite3.Connection, fingerprint: str, source_key: str, notice: Data, snapshot: Data,
                        deadline: int | None, reason: bool, now: int, *, target: Data | None = None,
                        source_item: Data | None = None) -> None:
        source_item = source_item or {}
        old_deadline = target["deadline"] if target else None
        db.execute("""INSERT OR IGNORE INTO candidates(fingerprint,source_key,title,detail,sources,snapshot,new_deadline,
                   old_deadline,target_task,task_version,needs_review,created,source_item_id,source_item_revision)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (fingerprint, source_key, notice["title"], notice["detail"], _json(notice["sources"]), _json(snapshot), deadline,
                    old_deadline, target["id"] if target else None, target["version"] if target else None,
                    reason, now, source_item.get("id"), source_item.get("revision")))

    @staticmethod
    def _matched_item(db: sqlite3.Connection, notice: Data, key: str) -> Data | None:
        matched = []
        for row in db.execute("SELECT payload,source_key FROM live_items WHERE report_key=?", (key,)):
            item = json.loads(row["payload"])
            if all(item["notice"][field] == notice[field] for field in _NOTICE_FIELDS):
                matched.append({**item, "source_key": row["source_key"]})
        return matched[0] if len(matched) == 1 else None

    def _observe_notice(self, db: sqlite3.Connection, notice: Data, kind: str, slot: str,
                        window_end: int, now: int) -> None:
        if not notice["title"].strip() or not eligible_new_candidate(notice):
            return
        source_key = _notice_key(notice, kind)
        if self._matched_item(db, notice, source_key):
            return
        old = db.execute("SELECT payload FROM observations WHERE source_key=?", (source_key,)).fetchone()
        previous = json.loads(old[0]) if old else {}
        changed = {key for key in _NOTICE_FIELDS if notice[key] != previous.get("notice", {}).get(key)}
        if previous.get("window_end", 0) > window_end:
            return
        if db.execute("SELECT DISTINCT 1 FROM candidates WHERE source_key=? AND source_item_id IS NOT NULL", (source_key,)).fetchone():
            return
        sequence = previous.get("sequence", 0) + bool(changed)
        observed = {"slot": slot, "notice": notice, "window_end": window_end, "sequence": sequence}
        db.execute("INSERT INTO observations VALUES (?,?) ON CONFLICT(source_key) DO UPDATE SET payload=excluded.payload",
                   (source_key, _json(observed)))
        if not changed:
            return
        deadline = notice["deadline_ts"] if "deadline_ts" in notice else _explicit_deadline(notice["deadline"])
        snapshot = {"slot": slot, "notice": notice,
                    "previous_evidence": {"slot": previous["slot"], "notice": previous["notice"]} if previous else None}
        linked = self._linked_tasks(db, source_key)
        target = linked[0] if len(linked) == 1 and linked[0]["status"] in _OPEN else None
        if target:
            snapshot["update_task_content"] = bool(changed.intersection({"title", "detail", "action", "sources"}))
            if "deadline" not in changed:
                deadline = target["deadline"]
        if previous:
            snapshot["review_reason"] = "日报来源内容有变化，请核对本次变化及此前处理状态"
        elif notice.get("deadline_needs_review") or (notice["deadline"] and deadline is None):
            snapshot["review_reason"] = "请结合通知原文核对期限"
        db.execute("UPDATE candidates SET status='superseded',version=version+1 WHERE source_key=? AND status IN ('pending','deferred')", (source_key,))
        fingerprint = _hash(["report", source_key, sequence])
        self._save_candidate(db, fingerprint, source_key, _task_notice(notice, kind), snapshot, deadline,
                             bool(snapshot.get("review_reason")), now, target=target)

    def publish_batch(self, batch: Data) -> Data:
        """原子保存一批采集事项、来源状态和对应待确认建议。"""
        batch_id, source_id = batch.get("batch_id"), batch.get("source_id")
        start, end = (_when(batch.get(key)) for key in ("window_start", "window_end"))
        scheduled, cutoff = (_when(batch.get(key)) for key in ("scheduled_at", "cutoff"))
        if (batch.get("schema_version", 1) != 1 or not isinstance(batch_id, str) or not _BATCH.fullmatch(batch_id)
                or not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", source_id)
                or scheduled is None or cutoff is None or not isinstance(batch.get("sources"), list)
                or not isinstance(batch.get("items"), list)):
            raise LocalStoreError(400, "schema", "事项批次格式无效")
        if start is None or end is None or start >= end:
            raise LocalStoreError(400, "invalid_window", "事项窗口无效")
        if len(batch["items"]) > 1000 or len(batch["sources"]) > 50:
            raise LocalStoreError(400, "schema", "事项批次数量超出上限")
        items = [_item(_object(raw)) for raw in batch["items"]]
        if len({item["id"] for item in items}) != len(items):
            raise LocalStoreError(400, "duplicate_item", "同批次不能重复事项编号")
        sources = [_monitor_source(row) for row in _rows(batch["sources"])]
        metadata = {"batch_id": batch_id, "source_id": source_id, "scheduled_at": scheduled,
                    "window_start": batch["window_start"], "window_end": batch["window_end"], "cutoff": cutoff,
                    "sources": sources}
        digest = _hash([metadata, items])
        now = int(unix_time())
        with self._transaction(write=True) as db:
            previous = db.execute("SELECT payload_hash FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
            if previous:
                if previous[0] != digest:
                    raise LocalStoreError(409, "batch_conflict", "同一批次内容不一致")
                return {"ok": True, "batch_id": batch_id, "duplicate": True}
            known_source = _settings(db, "item_source_id")
            if known_source and known_source != source_id:
                raise LocalStoreError(409, "source_conflict", "此数据目录已有其他采集端标识")
            db.execute("INSERT INTO batches VALUES (?,?,?,?,?)", (batch_id, scheduled, digest, _json(metadata), now))
            # 同一依据可能描述多个事项。用倒排表标记候选重复，保留各自稳定编号。
            by_evidence: dict[str, set[str]] = {}
            previous_items = {row["id"]: json.loads(row["payload"]) for row in db.execute("SELECT id,payload FROM live_items")}
            for item in (*previous_items.values(), *items):
                for evidence in item["evidence"]:
                    by_evidence.setdefault(evidence["id"], set()).add(item["id"])
            alias_counts: dict[str, int] = {}
            for item in items:
                key = _notice_key(item["notice"], _item_kind(item))
                alias_counts[key] = alias_counts.get(key, 0) + 1
            for item in items:
                related = set(item["possible_duplicate_of"])
                for evidence in item["evidence"]:
                    related.update(by_evidence[evidence["id"]])
                related.discard(item["id"])
                key = _notice_key(item["notice"], _item_kind(item))
                self._save_item(db, item, source_id, batch_id, now, key, alias_counts[key] == 1, sorted(related))
            _set(db, "item_source_id", source_id)
            collection = [row["collected_at"] for row in sources if row["collected_at"] is not None]
            self._publication(db, now, max(collection, default=None))
        return {"ok": True, "batch_id": batch_id, "items": len(items), "duplicate": False}

    def _save_item(self, db: sqlite3.Connection, item: Data, source_id: str, batch_id: str, now: int,
                   report_key: str, unique_alias: bool, related: list[str]) -> None:
        item_id, revision, notice = item["id"], item["revision"], item["notice"]
        digest = _hash(item)
        old = db.execute("SELECT * FROM live_items WHERE id=?", (item_id,)).fetchone()
        if old and revision <= old["revision"]:
            if revision == old["revision"] and digest == old["payload_hash"]:
                return
            raise LocalStoreError(409, "item_changed", "事项旧版本不能覆盖新依据")
        previous = json.loads(old["payload"]) if old else {}
        source_key = old["source_key"] if old else "item:" + _hash([source_id, item_id])
        aliases = db.execute("SELECT 1 FROM live_items WHERE report_key=? LIMIT 1", (report_key,)).fetchone()
        if not old and unique_alias and not aliases:
            observation = db.execute("SELECT payload FROM observations WHERE source_key=?", (report_key,)).fetchone()
            observed = json.loads(observation[0])["notice"] if observation else {}
            if observation and all(observed[field] == notice[field] for field in _NOTICE_FIELDS):
                source_key = report_key
        old_notice = previous.get("notice", {})
        changed = [field for field in _NOTICE_FIELDS if old and old_notice[field] != notice[field]]
        prior = db.execute("SELECT id,status,snapshot FROM candidates WHERE source_key=? ORDER BY id DESC LIMIT 1", (source_key,)).fetchone()
        saved = {**item, "possible_duplicate_of": related, "batch_id": batch_id, "updated_at": now}
        db.execute("""INSERT INTO live_items VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,
                   payload_hash=excluded.payload_hash,payload=excluded.payload,report_key=excluded.report_key,
                   updated_at=excluded.updated_at""", (item_id, revision, digest, _json(saved), report_key, source_key, now))
        if old:
            db.execute("UPDATE candidates SET status='superseded',version=version+1 WHERE source_item_id=? AND status IN ('pending','deferred')", (item_id,))
            db.execute("""UPDATE generation_requests SET status='stale',updated_at=?,last_error='item_changed'
                       WHERE source_key=? AND source_version=? AND status IN ('queued','failed','processing')""",
                       (now, source_key, str(old["revision"])))
        elif source_key == report_key and prior:
            # 日报观察与初次事项内容完全吻合，关联同一条建议并保留确认结果。
            snapshot = {**json.loads(prior["snapshot"]), "item_id": item_id, "item_revision": revision,
                        "evidence": item["evidence"], "possible_duplicate_of": related}
            db.execute("""UPDATE candidates SET source_item_id=?,source_item_revision=?,snapshot=?,version=version+1
                       WHERE id=? AND source_item_id IS NULL""", (item_id, revision, _json(snapshot), prior["id"]))
            return
        only_sources_added = bool(old and changed == ["sources"] and set(old_notice["sources"]) <= set(notice["sources"])
                                  and previous["deadline"] == item["deadline"])
        material = not old or (not only_sources_added and bool(changed or previous.get("deadline") != item["deadline"]))
        if not eligible_new_candidate(notice) or (not material and not (prior and prior["status"] in _REVIEW)):
            return
        linked = self._linked_tasks(db, source_key)
        target = linked[0] if len(linked) == 1 and linked[0]["status"] in _OPEN else None
        deadline = target["deadline"] if target and previous.get("deadline") == item["deadline"] else item["deadline"]
        reason = ""
        if len(linked) > 1:
            reason = "同一来源关联多个已接受任务，请人工核对"
        elif linked and not target:
            reason = "此前任务已完成或取消，请单独核对本次新要求"
        elif related:
            reason = "部分事项共享原始依据，请核对是否重复"
        elif old and not only_sources_added:
            reason = "事项来源有新版本，请核对本次变化及此前处理状态"
        snapshot = {"slot": "", "item_id": item_id, "item_revision": revision, "notice": notice,
                    "evidence": item["evidence"], "previous_revision": previous.get("revision"),
                    "changed_fields": changed, "previous_evidence": previous.get("evidence"),
                    "previous_notice": previous.get("notice"), "previous_status": prior["status"] if prior else None,
                    "possible_duplicate_of": related, "review_reason": reason,
                    "update_task_content": bool(target and set(changed).intersection({"title", "detail", "action", "sources"}))}
        self._save_candidate(db, _hash(["item", source_key, revision]), source_key, _task_notice(notice), snapshot, deadline,
                             bool(item["needs_review"] or reason or target), now, target=target, source_item=item)

    def _items(self, db: sqlite3.Connection, page: int, limit: int) -> Data:
        result = _paged(db, "live_items", "1", (), "updated_at DESC,id", page, limit)
        result["items"] = [json.loads(row["payload"]) for row in result["items"]]
        rows = db.execute("SELECT * FROM batches ORDER BY scheduled_at DESC,created_at DESC,rowid DESC LIMIT 10")
        recent = [{**json.loads(row["payload"]), "created_at": row["created_at"]} for row in rows]
        now = datetime.now(_ZONE)
        schedule = [datetime.combine(now.date(), time.fromisoformat(value), _ZONE) for value in self.batch_times]
        next_batch = next((entry for entry in schedule if entry > now), schedule[0] + timedelta(days=1)) if schedule else None
        result["meta"] = {"latest_batch": recent[0] if recent else None, "timezone": "Asia/Shanghai",
                          "batch_times": list(self.batch_times), "next_scheduled_at": int(next_batch.timestamp()) if next_batch else None,
                          "recent_batches": [{key: row[key] for key in ("batch_id", "scheduled_at", "created_at", "sources")}
                                             for row in recent]}
        return result

    @staticmethod
    def _public_request(row: sqlite3.Row) -> Data:
        result = {**dict(row), "reference": json.loads(row["reference"])}
        error = result["last_error"]
        result["error_code"] = error if result["status"] in ("stale", "failed") else ""
        return result

    def _resolve(self, db: sqlite3.Connection, body: Data) -> Data:
        if "item_id" in body:
            item_id = body["item_id"]
            revision = body.get("item_revision", body.get("source_revision"))
            if not isinstance(item_id, str) or type(revision) is not int:
                raise LocalStoreError(400, "invalid_notice", "事项定位信息无效")
            row = db.execute("SELECT revision,payload,source_key FROM live_items WHERE id=?", (item_id,)).fetchone()
            if row is None:
                raise LocalStoreError(404, "not_found", "事项不存在")
            if row["revision"] != revision:
                raise LocalStoreError(409, "item_changed", "事项依据刚刚更新，请重新核对")
            item = json.loads(row["payload"])
            reference = {"item_id": item_id, "item_revision": revision}
            resolved = {"reference": reference, "source_key": row["source_key"], "source_version": str(revision),
                        "notice": item["notice"], "item": item, "evidence": item["evidence"], "kind": None}
        else:
            slot, kind, index, digest = (body.get(key) for key in ("slot", "source_kind", "index", "report_hash"))
            if (not isinstance(slot, str) or not _SLOT.fullmatch(slot) or kind not in ("notices", "email_items")
                    or type(index) is not int or index < 0 or not isinstance(digest, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                raise LocalStoreError(400, "invalid_notice", "通知定位信息无效，请重新打开日报")
            data = self._report(db, slot)
            if data["report_hash"] != digest:
                raise LocalStoreError(409, "report_changed", "日报版本不一致，请重新打开后核对")
            notices = data["report"][kind]
            if index >= len(notices):
                raise LocalStoreError(404, "not_found", "通知不存在")
            notice = notices[index]
            key = _notice_key(notice, kind)
            item = self._matched_item(db, notice, key)
            reference = {"slot": slot, "source_kind": kind, "index": index, "report_hash": digest}
            resolved = {"reference": reference, "source_key": item["source_key"] if item else key,
                        "source_version": _hash(notice), "notice": notice, "item": item,
                        "evidence": item["evidence"] if item else [], "kind": kind}
        if is_verification_notice(resolved["notice"]):
            raise LocalStoreError(400, "verification_excluded", "验证码或账号验证邮件不生成任务")
        return resolved

    @staticmethod
    def _known_candidate(db: sqlite3.Connection, resolved: Data) -> int | None:
        common = "SELECT id FROM candidates WHERE source_key=? AND status IN ('pending','deferred','accepted')"
        args: list[Any] = [resolved["source_key"]]
        if item := resolved["item"]:
            common += " AND source_item_id=? AND source_item_revision=?"
            args.extend((item["id"], item["revision"]))
        row = db.execute(common + " ORDER BY CASE WHEN status='accepted' THEN 1 ELSE 0 END,id DESC LIMIT 1", args).fetchone()
        return row[0] if row else None

    def _enqueue(self, db: sqlite3.Connection, body: Data) -> Data:
        resolved = self._resolve(db, body)
        key, version, reference = (resolved[field] for field in ("source_key", "source_version", "reference"))
        request_id = "generation:" + _hash([key, version])
        previous = db.execute("SELECT * FROM generation_requests WHERE id=?", (request_id,)).fetchone()
        now = int(unix_time())
        if previous:
            # 手动重新选择已忽略的通知，允许再生成一条供确认。
            db.execute("""UPDATE generation_requests SET status='queued',candidate_id=NULL,last_error='',updated_at=?
                       WHERE id=? AND status='completed' AND EXISTS(SELECT 1 FROM candidates
                       WHERE id=generation_requests.candidate_id AND status='ignored')""", (now, request_id))
            reused = True
        else:
            candidate_id = self._known_candidate(db, resolved)
            reused = candidate_id is not None
            db.execute("""INSERT INTO generation_requests(id,source_key,source_version,reference,notice_title,status,
                       created_at,updated_at,candidate_id) VALUES(?,?,?,?,?,?,?,?,?)""",
                       (request_id, key, version, _json(reference), resolved["notice"]["title"][:300],
                        "completed" if reused else "queued", now, now, candidate_id))
        row = db.execute("SELECT * FROM generation_requests WHERE id=?", (request_id,)).fetchone()
        return {"queued": True, "reused": reused, "request": self._public_request(row)}

    @staticmethod
    def _set_generation(db: sqlite3.Connection, request_id: str, status: str, now: int, *,
                        candidate_id: int | None = None, error: str = "") -> None:
        db.execute("UPDATE generation_requests SET status=?,updated_at=?,candidate_id=?,last_error=? WHERE id=?",
                   (status, now, candidate_id, error, request_id))

    def _pending_generation(self, db: sqlite3.Connection, row: sqlite3.Row, now: int) -> Data | None:
        try:
            resolved = self._resolve(db, json.loads(row["reference"]))
        except LocalStoreError as exc:
            error = "item_changed" if exc.code == "item_changed" else "source_changed"
            self._set_generation(db, row["id"], "stale", now, error=error)
            return None
        candidate_id = self._known_candidate(db, resolved)
        if candidate_id is not None:
            self._set_generation(db, row["id"], "completed", now, candidate_id=candidate_id)
            return None
        return resolved

    def claim_generation(self, limit: int = 50, *, batch_id: str | None = None) -> list[Data]:
        """认领本批待生成请求，超时未完成的认领可在下一批重试。"""
        if type(limit) is not int or limit < 1:
            raise LocalStoreError(400, "invalid_number", "认领数无效")
        now = int(unix_time())
        jobs = []
        with self._transaction(write=True) as db:
            rows = db.execute("""SELECT * FROM generation_requests WHERE (status IN ('queued','failed')
                              OR (status='processing' AND updated_at<=?)) AND (last_batch IS NULL OR ? IS NULL OR last_batch<>?)
                              ORDER BY created_at,rowid""", (now - _RETRY_AFTER, batch_id, batch_id)).fetchall()
            for row in rows:
                resolved = self._pending_generation(db, row, now)
                if not resolved:
                    continue
                attempt = row["attempts"] + 1
                db.execute("""UPDATE generation_requests SET status='processing',updated_at=?,last_error='',
                           attempts=?,last_batch=? WHERE id=?""", (now, attempt, batch_id, row["id"]))
                notice = resolved["notice"]
                jobs.append({"request_id": row["id"], "source_key": row["source_key"],
                             "slot": resolved["reference"].get("slot") or batch_id or "", "attempt": attempt,
                             "notice": notice, "source_items": [notice]})
                if len(jobs) >= min(100, limit):
                    break
        return jobs

    def finish_generation(self, request_id: str, *, title: str = "", detail: str = "", error: str = "",
                          attempt: int | None = None) -> Data:
        """写入助手处理结果，草稿仍由用户确认后才成为任务。"""
        now = int(unix_time())
        with self._transaction(write=True) as db:
            row = db.execute("SELECT * FROM generation_requests WHERE id=?", (request_id,)).fetchone()
            if row is None:
                raise LocalStoreError(404, "not_found", "待生成请求不存在")
            if attempt is not None and attempt != row["attempts"]:
                raise LocalStoreError(409, "request_not_active", "该请求已由新批次认领")
            if row["status"] == "queued":
                raise LocalStoreError(409, "request_not_active", "该请求尚未被认领")
            if row["status"] == "processing":
                resolved = self._pending_generation(db, row, now)
                if resolved and error:
                    self._set_generation(db, request_id, "failed", now, error=error if error in _ERROR_CODES else "model_failed")
                elif resolved:
                    if (not isinstance(title, str) or not title.strip() or len(title) > 300
                            or not isinstance(detail, str) or len(detail) > 6000):
                        raise LocalStoreError(400, "invalid_draft", "生成的任务标题或详情格式无效")
                    self._save_generated_candidate(db, row, resolved, title.strip(), detail.strip(), now)
            result = db.execute("SELECT * FROM generation_requests WHERE id=?", (request_id,)).fetchone()
            return {"ok": True, "request_id": request_id, "status": result["status"], "request": self._public_request(result)}

    def _save_generated_candidate(self, db: sqlite3.Connection, row: sqlite3.Row, resolved: Data,
                                  title: str, detail: str, now: int) -> None:
        notice = resolved["notice"]
        snapshot = {"slot": "", **resolved["reference"], "notice": notice, "evidence": resolved["evidence"],
                    "review_reason": "由模型整理，请核对行动、要求与原文期限"}
        fingerprint = _hash(["generation", row["id"], row["attempts"]])
        drafted = {**_task_notice(notice, resolved["kind"]), "title": title, "detail": detail}
        item = resolved["item"]
        if item is not None:
            deadline = item["deadline"]
        elif "deadline_ts" in notice:
            deadline = notice["deadline_ts"]
        else:
            deadline = _explicit_deadline(notice["deadline"])
        self._save_candidate(db, fingerprint, resolved["source_key"], drafted, snapshot,
                             deadline, True, now, source_item=item)
        candidate_id = db.execute("SELECT id FROM candidates WHERE fingerprint=?", (fingerprint,)).fetchone()[0]
        self._set_generation(db, row["id"], "completed", now, candidate_id=candidate_id)
