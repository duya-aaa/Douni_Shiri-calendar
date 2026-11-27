"""桌面窗口读取统一的本地数据目录。"""
from __future__ import annotations

from pathlib import Path
from threading import Lock
from typing import Any, Callable

from local_store import LocalStore
from schedule_store import ScheduleStore, empty_schedule

Data = dict[str, Any]


class Client:
    def __init__(self, directory: Path, *, assistants_enabled: bool = False,
                 batch_times: tuple[str, ...] | None = None) -> None:
        self.store = LocalStore(directory, batch_times=batch_times)
        self.assistants_enabled = assistants_enabled
        self.generation_enabled = assistants_enabled and bool(batch_times)
        self._schedule_store = ScheduleStore(directory / "schedule.json")
        self._schedule_lock = Lock()
        self._schedule = empty_schedule()

    def request(self, method: str, path: str, payload: Data | None = None) -> Data:
        return self.store.request(method, path, payload)

    def _tasks(self) -> list[Data]:
        tasks: dict[int, Data] = {}
        page = self.request("GET", "/api/tasks?view=all&page=1&limit=100")
        for index in range(1, page["pages"] + 1):
            if index > 1:
                page = self.request("GET", f"/api/tasks?view=all&page={index}&limit=100")
            for task in page["items"]:
                current = tasks.get(task["id"])
                if current is None or task["version"] >= current["version"]:
                    tasks[task["id"]] = task
        return list(tasks.values())

    def _schedule_data(self) -> tuple[Data, str]:
        with self._schedule_lock:
            try:
                self._schedule = self._schedule_store.read()
            except (OSError, ValueError):
                return self._schedule, "本地课表暂时无法读取"
            return self._schedule, ""

    def update_schedule(self, change: Callable[[Data], Data]) -> Data:
        with self._schedule_lock:
            written = self._schedule_store.write(change(self._schedule_store.read()))
            if written is None:
                raise OSError("课表暂时无法保存")
            self._schedule = written
            return written

    def calendar_data(self) -> Data:
        schedule, warning = self._schedule_data()
        overview = self.request("GET", "/api/overview")
        tasks = self._tasks()
        candidates = self.request("GET", "/api/candidates?page=1&limit=100")
        reports = self.request("GET", "/api/reports?limit=100")["items"]
        return {
            "tasks": tasks,
            "tasks_ready": True,
            "schedule": schedule,
            "schedule_warning": warning,
            "reports": reports,
            "candidate_page": candidates,
            "overview": overview,
            "store_available": True,
            "assistants_enabled": self.assistants_enabled,
            "generation_enabled": self.generation_enabled,
            "status": "本地数据已就绪" if self.assistants_enabled else "纯本地月历模式",
        }
