"""桌面工作窗。请求在后台执行，所有 Tk 更新回到主线程。"""
from __future__ import annotations

import json
import time
import tkinter as tk
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from tkinter import messagebox, ttk
from typing import Any, Callable
from urllib.parse import quote
from glass_view import CELL_OUTSIDE, TEXT
from work_theme import style_window, wheel_host
from schedule_ui import ScheduleUI, Update
from monitor_data import report_issue
from work_pages import WorkPagesMixin, queue_key
from work_tasks import WorkTasksMixin, quick_deadlines

from work_content import (
    FIELD_LABELS, QUEUE_STATUS, SHANGHAI, TASK_STATUS, Data, ReadingPane,
    candidate_conflict, date_text, deadline_input, instant, item_notice, mapping,
    reader_text, records, report_notices, source_status, source_text, weather_text,
)

Request = Callable[..., Data]
Callback = Callable[[Data], None]
SECTIONS = {"tasks": "任务", "reports": "日报归档", "items": "运行监控", "schedule": "课表"}


class NoticeUnavailable(ValueError):
    """刷新后缺少原来源。"""


class BatchReviewRequired(ValueError):
    status = 409


class WorkUI(WorkTasksMixin, WorkPagesMixin):
    def __init__(self, root: tk.Tk, request: Request, changed: Callable[[], None],
                 get_state: Callable[[], Data] | None = None, *,
                 update_schedule: Update | None = None, on_saved: Callback | None = None) -> None:
        self.root, self.request, self.changed = root, request, changed
        self.get_state = get_state
        self.on_saved = on_saved
        self.task_query = tk.StringVar(master=root)
        self._task_query_trace = self.task_query.trace_add("write", self._task_search_changed)
        self._task_show_all = False
        self._task_result: Data = {}
        self.tree: ttk.Treeview | None = None
        self._checked_art: set[str] = set()
        self.rendered_task_filter: str | None = None
        self.candidate_count: int | None = None
        self.saved_candidates: dict[int, Data] = {}
        self.candidate_rows: list[Data] = []
        self.batch_progress: dict[str, int] | None = None
        self.batch_summary = tk.StringVar(master=root)
        self.schedule_ui = ScheduleUI(update_schedule, self._schedule_changed)
        self.window: tk.Toplevel | None = None
        self.dialog: tk.Toplevel | None = None
        self.pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix="shiri-work")
        self.jobs: dict[Future[Data], tuple[Callback, Callable[[Exception], None]]] = {}
        self.polling = False
        self._poll_job: str | None = None
        self.root.bind("<Destroy>", self._destroy, add="+")
        self.section = "tasks"
        self.task_filter = "candidates"
        self.task_default = True
        self.task_day: str | None = None
        self.items_tab = "items"
        self._items_search = ""
        self._only_abnormal = False
        self.report_slot: str | None = None
        self.load_version = 0
        self.route_version = 0
        self.route: tuple[str, object] | None = None
        self.view_loaded = False
        self.loaded_state: Data | None = None
        self.saved_tasks: dict[int, Data] = {}
        self.busy = False
        self.intents: dict[str, str] = {}
        self.pending: set[str] = set()
        self.queue: dict[tuple[object, ...], Data] = {}
        self.read_only = False
        self.assistants_enabled: bool | None = None
        self.detail_version = 0
        self.review: tuple[str, tuple[object, ...]] | None = None
        self.notice_review: Data | None = None
        self.review_check: int | None = None
        self.skip_review_once: int | None = None
        self.detail_stale = False
        self.selected_tasks: dict[str, Data] = {}

    def _destroy(self, event: tk.Event) -> None:
        if event.widget is not self.root:
            return
        if self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        if self._task_query_trace:
            try:
                self.task_query.trace_remove("write", self._task_query_trace)
            except tk.TclError:
                pass
            self._task_query_trace = ""
        self.jobs.clear()
        self.tree = None
        self.window = None
        self.dialog = None
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _submit(self, action: Callable[[], Data], success: Callback, failure: Callable[[Exception], None]) -> None:
        if not self.polling:
            self.polling = True
            self._poll_job = self.root.after(40, self._finish_jobs)
        self.jobs[self.pool.submit(action)] = success, failure

    def _finish_jobs(self) -> None:
        self._poll_job = None
        for job in list(self.jobs):
            if not job.done():
                continue
            success, failure = self.jobs.pop(job)
            try:
                data = job.result()
            except Exception as exc:
                failure(exc)
            else:
                success(data)
        if self.jobs:
            self._poll_job = self.root.after(40, self._finish_jobs)
        else:
            self.polling = False

    def _ensure_window(self) -> None:
        if self.window is not None:
            return
        self.window = tk.Toplevel(self.root)
        style_window(self.window)
        self.window.title("拾日 · 工作台")
        self.window.geometry("980x720")
        self.window.minsize(720, 520)
        self.window.protocol("WM_DELETE_WINDOW", self._close_window)
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill="both", expand=True)
        navigation = ttk.Frame(frame)
        navigation.pack(fill="x", pady=(0, 8))
        self.nav: dict[str, ttk.Button] = {}
        for view, label in SECTIONS.items():
            control = ttk.Button(navigation, text=label, style="Tab.TButton", command=lambda selected=view: self.open(selected))
            control.pack(side="left", padx=(0, 6))
            self.nav[view] = control
        ttk.Button(navigation, text="刷新", command=self._refresh).pack(side="right")
        self.sync_text = tk.StringVar(master=self.window)
        self.message = tk.StringVar(master=self.window)
        ttk.Label(frame, textvariable=self.sync_text, style="Meta.TLabel", wraplength=610).pack(anchor="w")
        ttk.Label(frame, textvariable=self.message, wraplength=610).pack(anchor="w", pady=(2, 6))
        self.view = ttk.Frame(frame)
        self.view.pack(fill="both", expand=True)

    def _close_window(self) -> None:
        self.load_version += 1
        self.route_version += 1
        self.route = None
        self.view_loaded = False
        self.loaded_state = None
        self.busy = False
        self._close_detail()
        self.schedule_ui.close()
        if self.window is not None:
            self.window.destroy()
        self.window = None

    def open(self, section: str, key: object = None) -> None:
        self._ensure_window()
        assert self.window is not None
        self.window.deiconify()
        self.window.lift()
        if section == "task" and key is not None:
            if not self.view.winfo_children():
                self.open("tasks")
            self._open_task(key)
            return
        if self.route == (section, key) and (self.view_loaded or self.busy):
            return
        self.route = section, key
        self.task_query.set("")
        self.task_day = None
        if section in {"tasks", "task", "overdue", "undated"}:
            self.section = "tasks"
            self.task_filter = {"overdue": "overdue", "undated": "undated"}.get(section, "candidates")
            self.task_default = self.task_filter == "candidates"
            if section == "tasks" and key is not None:
                self.task_day = str(key)
                self.task_filter = "day"
                self.task_default = False
        elif section == "schedule":
            self.section = "schedule"
        elif section == "items":
            self.section, self.items_tab = "items", "items"
        else:
            self.section = "reports"
            self.report_slot = str(key) if key is not None else None
        self._load()

    def _refresh(self) -> None:
        if self.section == "schedule" and self.get_state is not None:
            self.changed()
        elif self.get_state is not None:
            self.message.set("正在读取本地数据…")
            self.changed()
        else:
            self._load(keep_position=True)

    def _schedule_changed(self) -> None:
        if self.section == "schedule":
            self._load(keep_position=True)

    def refresh_if_idle(self) -> None:
        if self.window is None or self.pending:
            return
        state = self.get_state() if self.get_state is not None else None
        if self.section == "schedule":
            if self.dialog is not None or self.schedule_ui.active:
                return
            keys = ("schedule", "schedule_warning")
            if self.view_loaded and all((state or {}).get(key) == (self.loaded_state or {}).get(key) for key in keys):
                return
        new_task_state = self.section == "tasks" and state is not None and state is not self.loaded_state
        if self.busy and not new_task_state:
            return
        self._load(keep_position=True)

    @staticmethod
    def _task_rows(tasks: list[Data], view: str, day: str | None) -> Data:
        now = int(time.time())
        rows = []
        for task in tasks:
            deadline = task.get("deadline")
            if task.get("status") == "deleted":
                continue
            if view != "all" and task.get("status") not in {"pending", "doing"}:
                continue
            if view == "active" and ((task.get("snooze_until") or 0) > now or deadline is not None and deadline < now):
                continue
            if view == "overdue" and (deadline is None or deadline >= now):
                continue
            if view == "undated" and deadline is not None:
                continue
            if view == "day":
                when = instant(deadline)
                end = task.get("end_day") or (when.date().isoformat() if when else None)
                start = task.get("start_day") or end
                if not (start and end and day and start <= day <= end):
                    continue
            rows.append(task)
        # 按期限、编号升序，未定期限排在最后。
        rows.sort(key=lambda row: (row.get("deadline") is None, row.get("deadline") or 0, row["id"]))
        return {"items": rows, "total": len(rows), "page": 1, "pages": 1}

    @staticmethod
    def _task_view(view: str, default: bool, overview: Data) -> str:
        if (view == "candidates" or default) and (overview.get("_desktop_read_only") or (
            default and mapping(overview.get("counts")).get("pending_candidates") == 0
        )):
            return "active"
        return "candidates" if default else view

    @staticmethod
    def _snapshot_overview(state: Data) -> Data:
        return {
            **mapping(state.get("overview")),
            "_desktop_read_only": state.get("store_available") is False,
            "_desktop_status": state.get("status"),
            "_desktop_assistants_enabled": state.get("assistants_enabled"),
            "_desktop_generation_enabled": state.get("generation_enabled"),
        }

    def _snapshot_tasks(self, state: Data) -> list[Data]:
        rows = records(state.get("tasks"))
        if not self.saved_tasks:
            return rows
        tasks = {task["id"]: task for task in rows}
        for key, saved in list(self.saved_tasks.items()):
            if saved.get("status") == "deleted" and key not in tasks:
                del self.saved_tasks[key]
            elif tasks.get(key, {}).get("version", -1) >= saved["version"]:
                del self.saved_tasks[key]
            else:
                tasks[key] = saved
        return [task for task in tasks.values() if task.get("status") != "deleted"]

    def _snapshot_task_view(self, state: Data, overview: Data, view: str, day: str | None) -> Data:
        candidate = mapping(state.get("candidate_page"))
        counts = dict(mapping(overview.get("counts")))
        if type(candidate.get("total")) is int:
            counts["pending_candidates"] = candidate["total"]
        overview = {**overview, "counts": counts}
        view = self._task_view(view, self.task_default, overview)
        result: Data = {"overview": overview, "task_view": view}
        if view == "candidates":
            if counts.get("pending_candidates") == 0:
                result["data"] = {"items": [], "total": 0}
            elif isinstance(candidate.get("items"), list) and candidate.get("pages", 1) == 1:
                result["data"] = candidate
            else:
                result["read_candidate"] = candidate
        elif state.get("tasks_ready") and isinstance(state.get("tasks"), list):
            result["data"] = self._task_rows(self._snapshot_tasks(state), view, day)
        else:
            result["waiting"] = True
        return result

    @staticmethod
    def _fetch_all(call: Request, path: str, first: Data | None = None) -> Data:
        separator = "&" if "?" in path else "?"

        def read(page: int) -> Data:
            result = call("GET", f"{path}{separator}page={page}&limit=100")
            if not isinstance(result.get("items"), list):
                raise ValueError("本地列表格式无效。")
            return result

        initial = first if first and isinstance(first.get("items"), list) else read(1)
        rows = records(initial.get("items"))
        for page in range(2, int(initial.get("pages") or 1) + 1):
            rows.extend(records(read(page).get("items")))
        # 助手并发写入可能让同一记录出现在两页。
        unique = {}
        for index, row in enumerate(rows):
            identity = ("id", row["id"]) if row.get("id") is not None else ("index", index)
            prior = unique.get(identity)
            if not prior or (row.get("version") or 0) >= (prior.get("version") or 0):
                unique[identity] = row
        rows = list(unique.values())
        return {**initial, "items": rows, "total": len(rows), "page": 1, "pages": 1}

    def _read_all(self, path: str, first: Data | None = None, request: Request | None = None) -> Data:
        return self._fetch_all(request or self.request, path, first)

    @staticmethod
    def _fetch_candidate_page(first: Data, overview: Data, default: bool, active: Data | None,
                              request: Request) -> Data:
        data = WorkUI._fetch_all(request, "/api/candidates", first)
        counts = {**mapping(overview.get("counts")), "pending_candidates": data["total"]}
        result: Data = {"overview": {**overview, "counts": counts}}
        if default and data["total"] == 0:
            return {**result, "task_view": "active", **({"data": active} if active else {"waiting": True})}
        return {**result, "task_view": "candidates", "data": data}

    def _read_candidate_page(self, first: Data, overview: Data, default: bool, active: Data | None,
                             request: Request) -> Data:
        return self._fetch_candidate_page(first, overview, default, active, request)

    @staticmethod
    def _task_data(view: str, day: str | None, request: Request) -> Data:
        if view == "candidates":
            return WorkUI._fetch_all(request, "/api/candidates")
        if view in {"undated", "day"}:
            return WorkUI._task_rows(WorkUI._fetch_all(request, "/api/tasks?view=all")["items"], view, day)
        return WorkUI._fetch_all(request, f"/api/tasks?view={view}")

    @staticmethod
    def _fetch_view(section: str, view: str, day: str | None, slot: str | None,
                    state: Data | None, default: bool, call: Request) -> Data:
        result: Data = {}
        cached_overview = WorkUI._snapshot_overview(state) if state and mapping(state.get("overview")) else {}
        if cached_overview and (section != "items" or cached_overview.get("_desktop_read_only")):
            result["overview"] = cached_overview
        else:
            try:
                result["overview"] = call("GET", "/api/overview")
                if state is not None:
                    result["overview"].update(
                        {key: value for key, value in WorkUI._snapshot_overview(state).items()
                         if key.startswith("_desktop_")}
                    )
            except Exception as exc:
                result["overview_error"] = "本地运行概况暂不可用。" if section == "items" else str(exc)
                if cached_overview:
                    result["overview"] = cached_overview
        if section == "tasks":
            overview = mapping(result.get("overview"))
            view = WorkUI._task_view(view, default, overview)
            result["task_view"] = view
            try:
                result["data"] = WorkUI._task_data(view, day, call)
            except Exception as exc:
                result["data_error"] = str(exc)
        elif section == "reports":
            index = records(state.get("reports")) if state else []
            if index and all(row.get("slot") and ("window_end" in row or "window_start" in row) for row in index):
                result["reports"] = index
            else:
                try:
                    result["reports"] = call("GET", "/api/reports?limit=100").get("items") or []
                except Exception as exc:
                    result["reports_error"] = str(exc)
            reports = records(result.get("reports"))
            slot = slot or mapping(result.get("overview")).get("latest_slot") or (reports[0].get("slot") if reports else None)
            result["slot"] = slot
            if slot:
                try:
                    data = call("GET", f"/api/reports/{quote(str(slot), safe='')}")
                    if str(mapping(data.get("report")).get("slot")) != str(slot):
                        raise ValueError("收到的日报与指定时段不一致，请重试。")
                    result["data"] = data
                except Exception as exc:
                    result["report_error"] = str(exc)
        elif section == "items":
            sources = records(mapping(result.get("overview")).get("sources"))
            result["data"] = {"meta": {"local_sources": sources}}
            try:
                meta = call("GET", "/api/items?limit=1").get("meta")
                if not isinstance(meta, dict):
                    raise ValueError("缺少批次信息。")
                if sources:
                    meta = {**meta, "local_sources": sources}
                result["data"] = {"meta": meta}
            except Exception:
                result["data_error"] = "采集批次暂不可用。"
            try:
                reports = call("GET", "/api/reports?limit=20")
                rows = reports.get("diagnostics", reports.get("items"))
                if not isinstance(rows, list):
                    raise ValueError("缺少日报记录。")
                result["monitor_reports"] = [issue for row in records(rows) if (issue := report_issue(row))]
            except Exception:
                result["monitor_reports_error"] = "近期日报暂不可用。"
        if section == "reports" or section == "items":
            try:
                result["queue"] = WorkUI._fetch_queue(call)
            except Exception as exc:
                result["queue_error"] = "待生成队列暂不可用。" if section == "items" else str(exc)
        return result

    def _read_view(self, section: str, view: str, day: str | None, slot: str | None,
                   state: Data | None = None, default: bool = False, request: Request | None = None) -> Data:
        return self._fetch_view(section, view, day, slot, state, default, request or self.request)

    @staticmethod
    def _fetch_queue(call: Request) -> Data:
        return WorkUI._fetch_all(call, "/api/generation-requests")

    def _read_queue(self, request: Request | None = None) -> Data:
        return self._fetch_queue(request or self.request)

    def _remember_queue(self, data: Data) -> None:
        for row in records(data.get("items")):
            ref = mapping(row.get("reference"))
            if ref:
                self.queue[queue_key(ref)] = row

    def _set_candidate_count(self, count: int) -> None:
        self.candidate_count = count
        if self.window is not None:
            self.nav["tasks"].configure(text=f"任务（待确认 {count}）" if count else "任务")

    def _candidate_data(self, rows: list[Data]) -> Data:
        merged = []
        for row in rows:
            if (key := row.get("id")) is None:
                continue
            saved = self.saved_candidates.get(key)
            if saved and saved.get("version", -1) >= row.get("version", -1):
                row = saved
            elif saved:
                self.saved_candidates.pop(key, None)
            if row.get("status") in {"pending", "deferred"}:
                merged.append(row)
        return {"items": merged, "total": len(merged), "pages": 1, "page": 1}

    def _display_saved(self, result: Data) -> None:
        task = mapping(result.get("task"))
        key, saved_version = task.get("id"), task.get("version")
        if type(key) is int and type(saved_version) is int:
            if saved_version >= self.saved_tasks.get(key, {}).get("version", -1):
                self.saved_tasks[key] = task
        candidate = mapping(result.get("candidate"))
        candidate_id = candidate.get("id")
        if type(candidate_id) is int:
            old = next((row for row in self.candidate_rows if row.get("id") == candidate_id), {})
            if not old and self.get_state is not None:
                page = mapping(self.get_state().get("candidate_page"))
                old = next((row for row in records(page.get("items")) if row.get("id") == candidate_id), {})
            self.saved_candidates[candidate_id] = candidate
            count = self.candidate_count
            if count is not None and old.get("status") in {"pending", "deferred"} and candidate.get("status") not in {"pending", "deferred"}:
                self._set_candidate_count(max(0, count - 1))
        if self.on_saved is not None:
            self.on_saved(result)

    def _render_saved(self) -> None:
        if self.window is None or self.section != "tasks":
            return
        if self.task_filter == "candidates" and self.view_loaded:
            data = self._candidate_data(self.candidate_rows)
            self._set_candidate_count(data["total"])
        elif self.task_filter != "candidates":
            state = self.get_state() if self.get_state is not None else {"tasks": self._task_result.get("items")}
            data = self._task_rows(self._snapshot_tasks(state), self.task_filter, self.task_day)
        else:
            return
        for name, button in self.nav.items():
            button.state(["disabled"] if name == self.section else ["!disabled"])
        if self.tree is not None and self.rendered_task_filter == self.task_filter:
            checked, focused, offset = self.tree.selection(), self.tree.focus(), self.tree.yview()[0]
            self._task_result = data
            self._paint_task_counts()
            self._fill_tasks(checked, focused, offset)
        else:
            self._render_tasks(data, True)
        self.view_loaded = True

    def _submit_batch(self, rows: list[Data], op: str, deadline: int | None = None) -> None:
        candidate = self.task_filter == "candidates"
        bucket = "candidates" if candidate else "tasks"
        statistics = {"total": len(rows), "success": 0, "conflict": 0, "failure": 0}
        request = self.request
        self.batch_progress = statistics
        self._show_selection()

        def completed(kind: str) -> None:
            statistics[kind] += 1
            done = statistics["success"] + statistics["conflict"] + statistics["failure"]
            if self.window is not None:
                self.message.set(f"正在处理 {done} / {statistics['total']} 项")
            if done == statistics["total"]:
                self.batch_progress = None
                if self.window is not None:
                    review = "。请双击被跳过的建议逐条核对" if candidate and op == "accept" and statistics["conflict"] else ""
                    summary = f"成功 {statistics['success']} 项 / 冲突跳过 {statistics['conflict']} 项 / 失败 {statistics['failure']} 项{review}"
                    self.message.set(summary)
                    self.batch_summary.set(summary)
                    if self.section == "tasks":
                        self._show_selection()
                if statistics["success"] or statistics["failure"]:
                    self.changed()

        rejected = []
        for row in rows:
            path = f"/api/{bucket}/{row['id']}"
            if path in self.pending or type(row.get("version")) is not int:
                rejected.append("failure")
                continue
            precheck = None
            if candidate and op == "accept":
                if row.get("needs_review") is not False or row.get("target_task") or candidate_conflict(row, {}):
                    rejected.append("conflict")
                    continue
                if row.get("source_item_id") and "conflict" not in row:
                    def verify(path: str = path, version: int = row["version"]) -> None:
                        result = request("GET", path)
                        live = mapping(result.get("candidate"))
                        if (live.get("version") != version or live.get("needs_review") is not False
                                or live.get("target_task") or candidate_conflict(live, mapping(result.get("current_task")))):
                            raise BatchReviewRequired("请核对这项建议的当前来源。")
                    precheck = verify
            body = {"op": op, "version": row["version"]}
            if op == "deadline":
                body["deadline"] = deadline
            self._mutate(path, body, lambda _: completed("success"), self.message, sync=False,
                         on_error=lambda error: completed("conflict" if getattr(error, "status", 0) == 409 else "failure"),
                         precheck=precheck, request=request)
        for reason in rejected:
            completed(reason)

    def _load(self, keep_position: bool = False) -> None:
        if self.window is None:
            return
        self.load_version += 1
        version = self.load_version
        self.busy = True
        if not keep_position:
            self.route_version += 1
            self.view_loaded = False
        section = self.section
        view = self.task_filter if section == "tasks" else self.items_tab
        day, slot = self.task_day, self.report_slot
        state = self.get_state() if self.get_state is not None else None
        self.loaded_state = state
        default = self.task_default
        request = self.request
        self.message.set("正在读取…")
        for name, button in self.nav.items():
            button.state(["disabled"] if name == section else ["!disabled"])
        if section == "schedule":
            self.busy = False
            self._clear_view()
            self.sync_text.set("")
            self.message.set("")
            self.schedule_ui.render(self.view, self.window, (state or {}).get("schedule") or {},
                                    (state or {}).get("schedule_warning", ""), preserve=keep_position)
            self.view_loaded = True
            return
        if not keep_position:
            self._clear_view()

        def success(result: Data) -> None:
            if self.window is None or version != self.load_version:
                return
            self.busy = False
            self._show_overview(result)
            if "queue" in result:
                self._remember_queue(result["queue"])
            data = mapping(result.get("data"))
            if section == "tasks":
                if result.get("waiting"):
                    if not self.view_loaded:
                        self.task_filter = result["task_view"]
                        self._clear_view()
                        self._task_filters()
                    self.message.set("正在读取本地任务。")
                elif not result.get("data_error"):
                    self.task_filter = result["task_view"]
                    if self.task_filter == "candidates":
                        self.task_default = False
                        self.candidate_rows = records(data.get("items"))
                        data = self._candidate_data(self.candidate_rows)
                        self._set_candidate_count(data["total"])
                    self._render_tasks(data, keep_position)
                    self.view_loaded = True
            elif section == "reports":
                self._render_reports(result, keep_position)
                self.view_loaded = not (result.get("report_error") or result.get("reports_error"))
            else:
                self._render_items(result, keep_position)
                self.view_loaded = True
            if section != "items" and result.get("data_error"):
                self._load_failed(section, result["data_error"], keep_position and self.view_loaded)
            if keep_position:
                self._check_review()

        def failure(error: Exception) -> None:
            if self.window is None or version != self.load_version:
                return
            self.busy = False
            self._load_failed(section, str(error), keep_position and self.view_loaded)

        if section == "tasks" and state is not None:
            overview = self._snapshot_overview(state)
            local = self._snapshot_task_view(state, overview, view, day)
            candidate_page = local.get("read_candidate")
            if candidate_page is None:
                success(local)
                return
            self._show_overview(local)
            self.message.set("正在读取待确认事项…")
            if not self.view_loaded:
                self.task_filter = "candidates"
                self._clear_view()
                self._task_filters()
            active = (self._task_rows(self._snapshot_tasks(state), "active", None)
                      if default and state.get("tasks_ready") else None)
            self._submit(lambda: WorkUI._fetch_candidate_page(candidate_page, local["overview"], default, active, request),
                         success, failure)
            return

        self._submit(lambda: WorkUI._fetch_view(section, view, day, slot, state, default, request), success, failure)

    def _load_failed(self, section: str, error: str, preserve: bool) -> None:
        self.message.set("运行监控暂不可用，请重试读取。" if section == "items" else error)
        if not preserve or not self.view.winfo_children():
            self._clear_view()
            if section == "items":
                self._items_filters()
            elif section == "tasks":
                self._task_filters()
            ttk.Button(self.view, text="重试读取", command=self._load).pack(anchor="w", pady=5)

    def _show_overview(self, result: Data) -> None:
        overview = mapping(result.get("overview"))
        if overview:
            self.read_only = bool(overview.get("_desktop_read_only"))
            self.assistants_enabled = overview.get("_desktop_assistants_enabled")
            self.generation_enabled = overview.get("_desktop_generation_enabled")
            self._apply_detail_permissions()
        counts = mapping(overview.get("counts"))
        if type(counts.get("pending_candidates")) is int:
            self._set_candidate_count(counts["pending_candidates"])
        labels = [str(overview.get("_desktop_status") or "本地工作台")]
        if overview.get("last_collected_at"):
            labels.append(f"消息截止 {date_text(overview['last_collected_at'])}")
        if overview.get("last_sync_at"):
            labels.append(f"助手最近写入 {date_text(overview['last_sync_at'])}")
        self.sync_text.set(" · ".join(labels))
        self.message.set(result.get("overview_error") or "")

    def _clear_view(self) -> None:
        for child in self.view.winfo_children():
            child.destroy()
        wheel_host(self.view, None)
        self.tree: ttk.Treeview | None = None
        self.reading: ReadingPane | None = None
        self._checked_art.clear()

    def _close_detail(self) -> None:
        self.detail_version += 1
        self.review = None
        self.notice_review = None
        if self.dialog is not None:
            self.dialog.destroy()
        self.dialog = None

    def _detail(self, title: str) -> ReadingPane:
        self._close_detail()
        assert self.window is not None
        self.dialog = tk.Toplevel(self.window)
        style_window(self.dialog)
        self.dialog.title(title)
        self.dialog.transient(self.window)
        self.dialog.geometry("700x575")
        self.dialog.minsize(545, 390)
        self.dialog.protocol("WM_DELETE_WINDOW", self._close_detail)
        self.dialog.bind("<Escape>", lambda _: self._close_detail())
        frame = ttk.Frame(self.dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=title, wraplength=510, font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w", pady=(0, 7))
        pane = ReadingPane(frame)
        pane.pack(fill="both", expand=True)
        wheel_host(frame, pane.text)
        self.detail_actions = ttk.Frame(frame)
        self.detail_actions.pack(fill="x", pady=(8, 0))
        self.detail_message = tk.StringVar(master=self.dialog)
        ttk.Label(frame, textvariable=self.detail_message, wraplength=490).pack(anchor="w", pady=(4, 0))
        self.detail_controls: list[ttk.Widget] = []
        self.detail_writes: dict[ttk.Button, Callable[[], bool] | None] = {}
        self.detail_busy = False
        self.detail_stale = False
        return pane

    def _detail_button(self, label: str, run: Callable[[], None], group: ttk.Frame | None = None, *,
                       writes: bool = False, available: Callable[[], bool] | None = None) -> ttk.Button:
        control = ttk.Button(group or self.detail_actions, text=label, command=run)
        control.pack(side="left", padx=(0, 6))
        self.detail_controls.append(control)
        if writes:
            self.detail_writes[control] = available
            self._apply_detail_permissions()
        return control

    def _apply_detail_permissions(self) -> None:
        if self.dialog is None or self.detail_busy:
            return
        for control, available in self.detail_writes.items():
            enabled = not (self.read_only or self.detail_stale) and (available is None or available())
            control.state(["!disabled"] if enabled else ["disabled"])

    def _open_task(self, key: object, candidate: bool = False) -> None:
        title = "待确认事项" if candidate else "任务详情"
        pane = self._detail(title)
        pane.add("正在读取…")
        path = f"/api/{'candidates' if candidate else 'tasks'}/{quote(str(key), safe='')}"
        version = self.detail_version
        def success(data: Data) -> None:
            if version != self.detail_version:
                return
            if candidate:
                task = mapping(data.get("candidate"))
                current = mapping(data.get("current_task"))
                if task:
                    self._render_candidate(path, task, current)
                    return
            else:
                task = mapping(data.get("task"))
                if task:
                    self._render_task_detail(path, task)
                    return
            failure(ValueError("没有读到这项记录。"))

        def failure(error: Exception) -> None:
            if version == self.detail_version:
                pane.clear()
                pane.add(str(error))
                self._detail_button("重试读取", lambda: self._open_task(key, candidate))

        request = self.request
        self._submit(lambda: request("GET", path), success, failure)

    @staticmethod
    def _task_signature(data: Data) -> tuple[object, ...]:
        candidate = mapping(data.get("candidate"))
        task = candidate or mapping(data.get("task"))
        conflict = candidate_conflict(candidate, mapping(data.get("current_task"))) if candidate else False
        return task.get("version"), task.get("status"), conflict

    def _check_review(self) -> None:
        version = self.detail_version
        if self.read_only or self.detail_stale or self.review_check == version or self.pending:
            return
        if self.skip_review_once == version:
            self.skip_review_once = None
            return
        request = self.request
        if self.review is not None:
            path, signature = self.review
            candidate = path.startswith("/api/candidates/")
            key = path.rsplit("/", 1)[-1]
            def reload() -> None:
                self._open_task(key, candidate)
            def read() -> Data:
                return {"changed": WorkUI._task_signature(request("GET", path)) != signature}
        elif self.notice_review is not None:
            reference = self.notice_review
            def reload() -> None:
                self._reload_notice(reference)
            def read() -> Data:
                latest = WorkUI._fetch_notice(reference, request)
                return {"changed": queue_key(latest["reference"]) != queue_key(reference)}
        else:
            return

        def success(data: Data) -> None:
            if self.review_check == version:
                self.review_check = None
            if version == self.detail_version and data.get("changed"):
                self._mark_stale(reload)
        def failure(error: Exception) -> None:
            missing = isinstance(error, NoticeUnavailable) or getattr(error, "status", 0) == 404
            success({"changed": missing})
        self.review_check = version
        self._submit(read, success, failure)

    def _mark_stale(self, reload: Callable[[], None]) -> None:
        if self.detail_stale:
            return
        self.detail_stale = True
        for control in self.detail_controls:
            if not isinstance(control, ttk.Entry):
                control.state(["disabled"])
        self.detail_message.set("内容已有新版本。当前输入仍保留，请加载最新内容并重新核对。")
        self._detail_button("加载最新内容", reload)

    def _render_task_detail(self, path: str, task: Data, draft: tuple[str, str] | None = None) -> None:
        pane = self._detail(task.get("title") or "任务详情")
        self.review = path, self._task_signature({"task": task})
        pane.add(TASK_STATUS.get(task.get("status"), "待办"), "note")
        pane.add(task.get("detail") or "还没有补充说明。")
        pane.section("截止时间（北京时间）", date_text(task.get("deadline")))
        when = instant(task.get("snooze_until"))
        if when and when > datetime.now(SHANGHAI):
            pane.section("提醒已暂停至", date_text(task.get("snooze_until")))
        pane.section("全部来源与原始链接", source_text(task.get("sources")))

        def execute(op: str, **extra: Any) -> None:
            preserved = (title.get(), note.get("1.0", "end-1c")) if op == "deadline" else None
            self._mutate_detail(path, {"op": op, "version": task["version"], **extra},
                                lambda result: self._render_task_detail(path, result["task"], preserved),
                                lambda: self._open_task(task["id"]))

        if task.get("status") in {"done", "cancelled"}:
            self._detail_button("恢复为待办", lambda: execute("pending"), writes=True)
        else:
            if task.get("status") != "doing":
                self._detail_button("设为进行中", lambda: execute("doing"), writes=True)
            self._detail_button("标记完成", lambda: execute("done"), writes=True)
            self._detail_button("取消任务", lambda: execute("cancelled"), writes=True)
            self._detail_button("暂停提醒 24 小时", lambda: execute("snooze"), writes=True)

        def delete() -> None:
            if messagebox.askyesno("永久删除任务", "删除后无法恢复这项任务。确认删除？", parent=self.dialog):
                self._mutate_detail(path, {"op": "delete", "version": task["version"]},
                                    lambda _: self._close_detail(), lambda: self._open_task(task["id"]))

        self._detail_button("永久删除", delete, writes=True)
        content = ttk.Frame(self.detail_actions.master, style="Surface.TFrame", padding=7)
        content.pack(fill="x", before=self.detail_actions, pady=(6, 0))
        title_row = ttk.Frame(content, style="Surface.TFrame")
        title_row.pack(fill="x")
        ttk.Label(title_row, text="标题", style="Meta.TLabel").pack(side="left", padx=(0, 6))
        values = draft or (task.get("title") or "", task.get("detail") or "")
        title = ttk.Entry(title_row)
        title.insert(0, values[0])
        title.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.detail_controls.append(title)
        ttk.Label(content, text="备注", style="Meta.TLabel").pack(anchor="w")
        note = tk.Text(content, height=3, wrap="word", background=CELL_OUTSIDE, foreground=TEXT,
                       insertbackground=TEXT, relief="flat", undo=True)
        note.insert("1.0", values[1])
        note.pack(fill="x", pady=(0, 5))
        def save_content() -> None:
            end = instant(task.get("deadline"))
            execute("edit_calendar", title=title.get(), detail=note.get("1.0", "end-1c"),
                    start_day=task.get("start_day"),
                    end_day=task.get("end_day") or (end.date().isoformat() if end else None),
                    color=task.get("color"))
        self._detail_button("保存标题和备注", save_content, title_row, writes=True)
        form = ttk.Frame(content, style="Surface.TFrame")
        form.pack(fill="x", pady=(6, 0))
        ttk.Label(form, text="截止时间（北京）").pack(side="left", padx=(0, 6))
        value = tk.StringVar(master=form, value=date_text(task["deadline"], "") if instant(task.get("deadline")) else "")
        entry = ttk.Entry(form, width=20, textvariable=value)
        entry.pack(side="left", padx=(0, 6))
        self.detail_controls.append(entry)
        def save() -> None:
            try:
                deadline = deadline_input(value.get())
            except ValueError as exc:
                self.detail_message.set(str(exc))
                return
            execute("deadline", deadline=deadline)
        self._detail_button("保存期限", save, form, writes=True)
        ttk.Label(form, text="YYYY-MM-DD HH:MM，留空清除").pack(side="left")
        shortcuts = ttk.Frame(content, style="Surface.TFrame")
        shortcuts.pack(fill="x", pady=(6, 0))
        for name, deadline in quick_deadlines(datetime.now(SHANGHAI), task.get("deadline")).items():
            self._detail_button(name, lambda stamp=deadline: execute("deadline", deadline=stamp), shortcuts, writes=True)

    def _render_candidate(self, path: str, candidate: Data, current: Data) -> None:
        pane = self._detail(candidate.get("title") or "待确认事项")
        self.review = path, self._task_signature({"candidate": candidate, "current_task": current})
        snapshot = mapping(candidate.get("snapshot"))
        conflict = candidate_conflict(candidate, current)
        pane.add(candidate.get("detail") or "请结合来源和期限确认这项任务。")
        if candidate.get("target_task") or candidate.get("old_deadline") is not None:
            pane.section("原期限", date_text(candidate.get("old_deadline")))
            pane.section("通知中的新期限", date_text(candidate.get("new_deadline")))
        else:
            pane.section("建议期限（北京时间）", date_text(candidate.get("new_deadline")))
        if current:
            pane.section("对应的当前任务", current.get("title"))
            pane.add(f"{TASK_STATUS.get(current.get('status'), '待办')} · 当前期限 {date_text(current.get('deadline'))}")
        if candidate.get("target_task"):
            pane.button("查看对应任务 / 手动修改期限", lambda: self._open_task(candidate["target_task"]))
        if conflict:
            pane.add("对应任务或来源已变化。请比较最新任务与原文后手动处理。", "note")
        elif candidate.get("needs_review"):
            pane.add("请核对原文、事项和期限，确认后勾选下方复核。", "note")
        prior_status = snapshot.get("previous_status")
        if prior_status:
            pane.section("此前处理状态", "待确认" if prior_status == "pending" else TASK_STATUS.get(prior_status, "已处理"))
        if snapshot.get("previous_revision") is not None and snapshot.get("item_revision") is not None:
            pane.section("来源修订", f"此前第 {snapshot['previous_revision']} 版 → 本次第 {snapshot['item_revision']} 版")
        pane.section("本次变化", "、".join(FIELD_LABELS[field] for field in snapshot.get("changed_fields") or [] if field in FIELD_LABELS))
        if snapshot.get("possible_duplicate_of"):
            pane.section("疑似重复", "来源关联尚待核对，请查看原始消息。")
        pane.section("来源依据", snapshot.get("evidence") or snapshot.get("notice"))
        pane.section("此前事项内容", snapshot.get("previous_notice"))
        pane.section("此前依据", snapshot.get("previous_evidence"))
        if snapshot.get("source_previous_deadline") not in (None, ""):
            pane.section("来源中此前的期限", date_text(snapshot["source_previous_deadline"]))
        pane.section("需要核对的原因", snapshot.get("review_reason"))
        pane.section("全部来源与原始链接", source_text(candidate.get("sources")))
        if candidate.get("status") not in {"pending", "deferred"}:
            pane.add(f"这条建议{TASK_STATUS.get(candidate.get('status'), '已处理')}。", "note")
            if candidate.get("result_task") and not candidate.get("target_task"):
                pane.button("查看已生成的任务", lambda: self._open_task(candidate["result_task"]))
            return
        reviewed = tk.BooleanVar(master=self.dialog)
        def execute(op: str) -> None:
            if op == "accept" and (conflict or (candidate.get("needs_review") and not reviewed.get())):
                self.detail_message.set("请先完成原文复核。")
                return
            self._mutate_detail(path, {"op": op, "version": candidate["version"]}, lambda _: self._close_detail(),
                                lambda: self._open_task(candidate["id"], True))
        if not conflict:
            accept_label = "加入待办"
            if candidate.get("target_task"):
                accept_label = "应用内容更新" if snapshot.get("update_task_content") else "应用期限更新"
            self._detail_button(accept_label, lambda: execute("accept"), writes=True,
                                available=reviewed.get if candidate.get("needs_review") else None)
            if candidate.get("needs_review"):
                check = ttk.Checkbutton(self.detail_actions, text="我已核对事项与期限", variable=reviewed,
                                        command=self._apply_detail_permissions)
                check.pack(side="right")
                self.detail_controls.append(check)
        self._detail_button("稍后处理", lambda: execute("later"), writes=True)
        self._detail_button("忽略建议", lambda: execute("ignore"), writes=True)

    def _open_notice(self, notice: Data, reference: Data | None, supplement: bool = False) -> None:
        pane = self._detail(notice.get("title") or "完整通知")
        pane.add(notice.get("detail") or "原文未提供更多说明。")
        pane.section("需要做的事", notice.get("action"))
        pane.section("原文期限", date_text(notice.get("deadline"), "未提供明确期限，请以原文说明为准。"))
        for key, label in (("time", "通知时间"), ("received", "收到时间")):
            if notice.get(key) not in (None, ""):
                pane.section(label, date_text(notice[key]))
        pane.section("全部来源与原始链接", source_text(notice.get("sources")))
        pane.section("原始消息依据", [value.get("text") or reader_text(value) for value in records(notice.get("evidence"))])
        if notice.get("possible_duplicate_of"):
            pane.section("疑似重复", "请人工核对原始消息和相关事项。")
        if supplement:
            pane.add("补充记录仅供回顾。需要设置任务时，请从对应日报或待确认建议核对最新依据。", "note")
            return
        if reference is None:
            pane.add("当前未提供可提交的日报来源版本。", "note")
            return
        self.notice_review = reference
        queued = self.queue.get(queue_key(reference))
        if queued:
            pane.add(QUEUE_STATUS.get(queued.get("status"), "已加入待生成队列"), "heading")
            if queued.get("candidate_id"):
                pane.button("查看关联建议", lambda: self._open_task(queued["candidate_id"], True))
            if queued.get("status") == "stale":
                self._detail_button("加载最新来源", lambda: self._reload_notice(reference))
            return
        if reason := self.generation_unavailable_reason():
            pane.add(reason, "note")
            return
        pane.add("设置为任务后进入待生成队列，由下一更新批次整理为待确认卡片。", "note")
        self._detail_button("设置为任务", lambda: self._mutate_detail(
            "/api/notice-task", reference, lambda _: self._open_notice(notice, reference),
            lambda: self._reload_notice(reference), notice=True), writes=True)

    @staticmethod
    def _fetch_notice(reference: Data, call: Request) -> Data:
        if reference.get("item_id"):
            page = 1
            while True:
                result = call("GET", f"/api/items?page={page}&limit=100")
                for item in records(result.get("items")):
                    if item.get("id") == reference["item_id"]:
                        return {"notice": item_notice(item), "reference": {"item_id": item["id"], "item_revision": item["revision"]}}
                if page >= int(result.get("pages") or 1):
                    break
                page += 1
        else:
            slot = reference["slot"]
            result = call("GET", f"/api/reports/{quote(str(slot), safe='')}")
            report = mapping(result.get("report"))
            if report.get("slot") == slot:
                for notice, latest in report_notices(report, result.get("report_hash")):
                    if latest and (latest["source_kind"], latest["index"]) == (reference["source_kind"], reference["index"]):
                        return {"notice": notice, "reference": latest}
        raise NoticeUnavailable("找不到这条来源，请回到列表重新核对。")

    def _read_notice(self, reference: Data, request: Request | None = None) -> Data:
        return self._fetch_notice(reference, request or self.request)

    def _reload_notice(self, reference: Data) -> None:
        version = self.detail_version
        self.detail_message.set("正在读取最新来源…")
        def success(result: Data) -> None:
            if version == self.detail_version:
                self._open_notice(result["notice"], result["reference"])
        def failure(error: Exception) -> None:
            if version == self.detail_version:
                self.detail_message.set(str(error))
        request = self.request
        self._submit(lambda: WorkUI._fetch_notice(reference, request), success, failure)

    def _create_task(self) -> None:
        pane = self._detail("新建任务")
        pane.add("创建后可在任务详情中设置截止时间。", "note")
        entry = ttk.Entry(self.detail_actions, width=34)
        entry.pack(side="left", padx=(0, 6))
        self.detail_controls.append(entry)
        entry.focus_set()
        def create() -> None:
            title = entry.get().strip()
            if not title or len(title) > 300:
                self.detail_message.set("请输入 1 到 300 字的任务名称。")
                return
            route_version = self.route_version
            def success(result: Data) -> None:
                if route_version == self.route_version:
                    self.route = "tasks", None
                    self.section, self.task_filter, self.task_day = "tasks", "active", None
                    self.task_default = False
                self._render_task_detail(f"/api/tasks/{result['task']['id']}", result["task"])
            self._mutate_detail("/api/tasks", {"title": title}, success)
        self._detail_button("创建任务", create, writes=True)
        entry.bind("<Return>", lambda _: create())

    def _mutate_detail(self, path: str, payload: Data, success: Callback,
                       reload: Callable[[], None] | None = None, *, notice: bool = False) -> None:
        if self.detail_stale:
            return
        self._mutate(path, payload, success, self.detail_message, detail=True, conflict=reload, notice=notice)

    def _mutate(self, path: str, payload: Data, success: Callback, message: tk.StringVar, *, detail: bool = False,
                conflict: Callable[[], None] | None = None, notice: bool = False, sync: bool = True,
                on_error: Callable[[Exception], None] | None = None,
                precheck: Callable[[], None] | None = None, request: Request | None = None) -> None:
        if self.read_only:
            message.set("本地数据暂不可用，请刷新后重试。")
            return
        if path in self.pending:
            return
        version = self.detail_version
        route_version = self.route_version
        inputs = [(control, "disabled" in control.state()) for control in self.detail_controls] if detail else []
        if detail:
            self.detail_busy = True
        for control, _ in inputs:
            control.state(["disabled"])
        self.pending.add(path)
        signature = f"{path}:{json.dumps(payload, sort_keys=True, ensure_ascii=False)}"
        request_id = self.intents.setdefault(signature, str(uuid.uuid4()))
        if sync:
            message.set("正在加入队列…" if notice else "正在保存…")
        call = request or self.request

        def save() -> Data:
            if precheck is not None:
                precheck()
            result = call("POST", path, {**payload, "request_id": request_id})
            if notice and (result.get("queued") is not True or not mapping(result.get("request")).get("id")):
                raise ValueError("本地待生成队列记录无效。")
            return result

        def finish(result: Data) -> None:
            self.pending.discard(path)
            self.intents.pop(signature, None)
            self._display_saved(result)
            if notice:
                request = mapping(result.get("request"))
                self.queue[queue_key(payload)] = request
            if self.window is not None:
                if on_error is not None or (detail and version == self.detail_version) or (not detail and route_version == self.route_version):
                    if detail:
                        self.detail_busy = False
                    if sync:
                        message.set("已保存。")
                    success(result)
                    if detail:
                        self.skip_review_once = self.detail_version
                if notice:
                    self._refresh_page_queue()
                elif result.get("task") or result.get("candidate"):
                    self._render_saved()
            elif on_error is not None:
                success(result)
            if sync:
                self.changed()

        def failure(error: Exception) -> None:
            self.pending.discard(path)
            status, code = getattr(error, "status", 0), getattr(error, "code", "")
            if isinstance(status, int) and 400 <= status < 500:
                self.intents.pop(signature, None)
            if on_error is not None:
                on_error(error)
                return
            if self.window is None or (detail and version != self.detail_version) or (
                not detail and route_version != self.route_version
            ):
                return
            if detail:
                self.detail_busy = False
            for control, disabled in inputs:
                control.state(["disabled"] if disabled else ["!disabled"])
            self._apply_detail_permissions()
            if status == 409 and code not in {"model_busy", "source_ambiguous"} and conflict is not None:
                if detail:
                    self._mark_stale(conflict)
                else:
                    conflict()
                    self._load(keep_position=True)
                return
            message.set(str(error))

        self._submit(save, finish, failure)
