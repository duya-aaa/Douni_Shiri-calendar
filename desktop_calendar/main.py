"""拾日桌面入口。本地查询在后台完成，Tk 主线程处理窗口事件。"""
from __future__ import annotations

import ctypes
import faulthandler
import hashlib
import json
import sqlite3
import sys
import time
import tkinter as tk
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tkinter import messagebox
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from local_store import LocalStoreError
from project_config import data_dir, load_config, monitor_batch_times
from calendar_ui import CalendarUI, WM_LBUTTONUP, WM_TRAY
from client import Client
from work_ui import WorkUI


def save_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read_reminders(path: Path) -> dict[str, int]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {key: stamp for key, stamp in value.items() if type(stamp) is int}


class Desktop:
    def __init__(self, root: tk.Tk, local: Path, *, assistants_enabled: bool,
                 batch_times: tuple[str, ...], tray_name: str) -> None:
        self.root = root
        self.client = Client(local, assistants_enabled=assistants_enabled, batch_times=batch_times)
        self.state: dict[str, Any] = {
            "tasks": [], "reports": [], "status": "正在读取月历", "store_available": True,
            "assistants_enabled": assistants_enabled,
            "generation_enabled": self.client.generation_enabled,
        }
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="shiri")
        self.jobs: dict[Future, Callable[[Future], None]] = {}
        self.poll_job: str | None = None
        self.fetching = self.pending = False
        self.calendar_intents: dict[str, str] = {}
        self.next_check: str | None = None
        self.work = WorkUI(root, self.client.request, self.refresh, get_state=lambda: self.state,
                           update_schedule=self.update_schedule, on_saved=self._work_saved)
        self.calendar = CalendarUI(root, self.open_work, lambda: self.state, on_task_action=self.task_action,
                                   tray_name=tray_name)
        self.sent_file = local / "reminded.json"
        self.reminders_dirty = False
        self.sent = read_reminders(self.sent_file)
        self.refresh()

    def background(self, operation: Callable[[], Any], done: Callable[[Future], None]) -> None:
        self.jobs[self.pool.submit(operation)] = done
        if self.poll_job is None:
            self.poll_job = self.root.after(80, self.finish_jobs)

    def finish_jobs(self) -> None:
        self.poll_job = None
        for future in list(self.jobs):
            if future.done():
                self.jobs.pop(future)(future)
        if self.jobs and self.poll_job is None:
            self.poll_job = self.root.after(80, self.finish_jobs)

    def refresh(self) -> None:
        if self.next_check:
            self.root.after_cancel(self.next_check)
            self.next_check = None
        if self.fetching:
            self.pending = True
            return
        self.fetching = True
        self.refresh_started = time.monotonic()
        self.background(self.client.calendar_data, self.received)

    def received(self, job: Future) -> None:
        self.fetching = False
        if self.pending:
            # 本轮读取期间已经保存了任务，直接重读，避免旧列表覆盖刚提交的结果。
            self.pending = False
            self.next_check = self.root.after_idle(self.refresh)
            return
        # 从上一轮起点计时，避免读取耗时逐轮叠加到提醒检查间隔。
        delay = max(1000, int((45 - (time.monotonic() - self.refresh_started)) * 1000))
        self.next_check = self.root.after(delay, self.refresh)
        previous = self.state
        try:
            self.state = job.result()
        except Exception as exc:
            self.state = {**previous, "store_available": False, "status": f"本地数据暂不可用：{exc}"}
        if previous != self.state:
            self.calendar.refresh()
        self.work.refresh_if_idle()
        if self.state.get("store_available"):
            self.remind()

    def remind(self) -> None:
        now = time.time()
        due = []
        current = {}
        for task in self.state.get("tasks", []):
            deadline = task.get("deadline")
            if not deadline or task.get("status") not in ("pending", "doing"):
                continue
            key = str(task["id"])
            if self.sent.get(key) == deadline:
                current[key] = deadline
            elif deadline <= now and (task.get("snooze_until") or 0) <= now:
                due.append(task["title"])
                current[key] = deadline
        if due:
            if not self.calendar.notify(f"拾日 · {len(due)} 项任务已到期", "、".join(due)[:180]):
                return
        if current != self.sent:
            self.sent = current
            self.reminders_dirty = True
        if self.reminders_dirty:
            try:
                save_json(self.sent_file, current)
            except OSError:
                self.state["status"] += " · 提醒记录暂时无法保存"
                self.calendar.refresh()
            else:
                self.reminders_dirty = False

    def open_work(self, section: str, key: object = None) -> None:
        if section == "schedule_import":
            self.work.open("schedule")
            self.work.schedule_ui.import_file(self.work.window or self.root, self.state.get("schedule") or {})
        elif section == "schedule_course" and isinstance(key, tuple):
            day, course = key
            self.work.schedule_ui.occurrence(self.calendar.window, day, course)
        else:
            self.work.open(section, key)

    def update_schedule(self, change: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        schedule = self.client.update_schedule(change)
        if self.fetching:
            self.pending = True
        self.state = {**self.state, "schedule": schedule, "schedule_warning": ""}
        self.calendar.refresh()

    def _work_saved(self, result: dict[str, Any]) -> None:
        task, candidate = result.get("task"), result.get("candidate")
        if not isinstance(task, dict) and not isinstance(candidate, dict):
            return
        if self.fetching:
            self.pending = True
        state = dict(self.state)
        if isinstance(task, dict):
            rows = {row["id"]: row for row in state.get("tasks", [])}
            if task.get("version", 0) >= rows.get(task["id"], {}).get("version", -1):
                if task.get("status") == "deleted":
                    rows.pop(task["id"], None)
                else:
                    rows[task["id"]] = task
            state["tasks"] = list(rows.values())
        if isinstance(candidate, dict):
            page = state.get("candidate_page")
            if isinstance(page, dict) and isinstance(page.get("items"), list):
                rows = {row["id"]: row for row in page["items"]}
                old = rows.get(candidate["id"], {})
                if candidate.get("version", 0) >= old.get("version", -1):
                    if candidate.get("status") in {"pending", "deferred"}:
                        rows[candidate["id"]] = candidate
                    else:
                        rows.pop(candidate["id"], None)
                state["candidate_page"] = {**page, "items": list(rows.values()), "total": len(rows)}
                overview = state.get("overview") or {}
                state["overview"] = {**overview, "counts": {**(overview.get("counts") or {}),
                                                           "pending_candidates": len(rows)}}
        self.state = state
        if isinstance(task, dict):
            self.calendar.refresh()

    def task_action(self, op: str, payload: dict[str, Any], done: Callable[[str | None], None]) -> None:
        if self.state.get("store_available") is False:
            done("本地数据暂不可用，请刷新后重试。")
            return
        body = dict(payload)
        if op == "create":
            path = "/api/calendar-tasks"
        else:
            path = f"/api/tasks/{int(body.pop('id'))}"
            body["op"] = "edit_calendar" if op == "edit" else op
        intent = json.dumps([path, body], sort_keys=True, ensure_ascii=False)
        body["request_id"] = self.calendar_intents.setdefault(intent, str(uuid.uuid4()))

        def saved(job: Future) -> None:
            try:
                task = job.result()["task"]
            except Exception as exc:
                if isinstance(exc, LocalStoreError) and exc.status == 409:
                    done("任务已在其他操作中更新。请保留所需草稿，按 Esc 关闭编辑，再打开最新任务核对。")
                    self.refresh()
                else:
                    done(str(exc))
                return
            self.calendar_intents.pop(intent, None)
            self._work_saved({"task": task})
            done(None)
            self.work.refresh_if_idle()
            self.refresh()

        self.background(lambda: self.client.request("POST", path, body), saved)


def main() -> None:
    root = tk.Tk()
    root.withdraw()
    try:
        config = load_config()
        local = data_dir(config)
        batch_times = monitor_batch_times(config)
    except (OSError, ValueError) as exc:
        messagebox.showerror("拾日启动失败", str(exc), parent=root)
        root.destroy()
        return
    assistants_enabled = bool(config["ai"]["enabled"] and (
        config["chat"]["enabled"] or config["email"]["enabled"]
    ))
    instance = hashlib.sha256(str(local).casefold().encode("utf-8")).hexdigest()[:16]
    tray_name = f"ShiriCalendarTray-{instance}"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int
    mutex = kernel.CreateMutexW(None, False, f"Local\\ShiriDesktopCalendar-{instance}")
    if mutex and ctypes.get_last_error() == 183:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
        user32.FindWindowW.restype = ctypes.c_void_p
        user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        tray = user32.FindWindowW("STATIC", tray_name)
        if not tray or not user32.PostMessageW(tray, WM_TRAY, 1, WM_LBUTTONUP):
            messagebox.showinfo("拾日", "月历正在启动，请稍后从托盘打开。", parent=root)
        root.destroy()
        kernel.CloseHandle(mutex)
        return
    fault_log = None
    try:
        local.mkdir(parents=True, exist_ok=True)
        fault_log = (local / "desktop-fault.log").open("ab")
        faulthandler.enable(file=fault_log)
    except OSError:
        pass
    desktop: Desktop | None = None
    try:
        try:
            desktop = Desktop(root, local, assistants_enabled=assistants_enabled, batch_times=batch_times,
                              tray_name=tray_name)
        except (OSError, ValueError, sqlite3.Error, LocalStoreError) as exc:
            messagebox.showerror("拾日启动失败", f"无法打开本地数据目录：{exc}", parent=root)
            root.destroy()
            return
        root.mainloop()
    finally:
        if fault_log is not None:
            faulthandler.disable()
            fault_log.close()
        if mutex:
            kernel.CloseHandle(mutex)
        if desktop is not None:
            desktop.pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    main()
