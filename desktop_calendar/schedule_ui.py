"""工作台课表管理和单次课程调整。"""
from __future__ import annotations

import tkinter as tk
from datetime import date, datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable

from glass_view import BEIJING
from schedule_store import courses_for_day, import_schedule, normalize_course, normalize_override, parse_schedule, teaching_week
from work_theme import ScrollFrame, card_frame, single_line, style_window, wheel_host, wrapped_label

Data = dict[str, Any]
Update = Callable[[Callable[[Data], Data]], None]
Fields = list[tuple[str, str, object]]
TEXT_FIELDS = [("room", "教室"), ("teacher", "教师"), ("note", "备注")]
ACTIONS = {"modify": "改课", "cancel": "停课", "add": "加课"}


class ScheduleUI:
    def __init__(self, update: Update | None, changed: Callable[[], None]) -> None:
        self.update = update
        self.changed = changed
        self.dialog: tk.Toplevel | None = None
        self.choosing_file = False
        self.page_scroll: ScrollFrame | None = None

    @property
    def active(self) -> bool:
        return self.dialog is not None or self.choosing_file

    def close(self) -> None:
        if self.dialog is not None:
            self.dialog.destroy()
            self.dialog = None

    def _open(self, parent: tk.Misc, title: str, *, scroll: bool = False) -> ttk.Frame:
        self.close()
        self.dialog = tk.Toplevel(parent)
        style_window(self.dialog)
        self.dialog.title(title)
        self.dialog.transient(parent)
        self.dialog.protocol("WM_DELETE_WINDOW", self.close)
        self.dialog.bind("<Escape>", lambda _: self.close())
        self.dialog.grab_set()
        frame = ttk.Frame(self.dialog, padding=16)
        frame.pack(fill="both", expand=True)
        if scroll:
            self.dialog.geometry("540x520")
            self.dialog.minsize(360, 250)
            pane = ScrollFrame(frame)
            pane.pack(fill="both", expand=True)
            return pane.body
        return frame

    def _save(self, parent: tk.Misc, change: Callable[[Data], Data]) -> None:
        if self.update is None:
            return
        try:
            self.update(change)
        except (OSError, ValueError) as exc:
            messagebox.showerror("课表未保存", str(exc), parent=self.dialog or parent)
            return
        self.close()
        self.changed()

    def _form(self, parent: tk.Misc, title: str, fields: Fields,
              commit: Callable[[Data, dict[str, str]], Data], *,
              hint: str = "", actions: list[tuple[str, Callable[[Data], Data]]] | None = None) -> None:
        frame = self._open(parent, title, scroll=True)
        frame.columnconfigure(1, weight=1)
        if hint:
            wrapped_label(frame, hint, style="Meta.TLabel").grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        values = {}
        for row, (name, label, value) in enumerate(fields, 1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
            variable = values[name] = tk.StringVar(master=frame, value=str(value))
            ttk.Entry(frame, textvariable=variable, width=36).grid(row=row, column=1, sticky="ew", pady=3)
        buttons = ttk.Frame(frame)
        buttons.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        for label, action in actions or []:
            ttk.Button(buttons, text=label, command=lambda op=action: self._save(parent, op)).pack(side="left", padx=(0, 5))
        ttk.Button(buttons, text="保存", command=lambda: self._save(
            parent, lambda data: commit(data, {k: v.get().strip() for k, v in values.items()})
        )).pack(side="right")

    def import_file(self, parent: tk.Misc, schedule: Data) -> None:
        if self.update is None:
            return
        self.choosing_file = True
        try:
            selected = filedialog.askopenfilename(
                parent=parent, title="导入课表",
                filetypes=[("WakeUp 课程表", "*.wakeup_schedule"), ("WakeUp JSON", "*.json"), ("iCalendar", "*.ics")],
            )
        finally:
            self.choosing_file = False
        if not selected:
            return
        try:
            incoming = parse_schedule(Path(selected))
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法导入课表", str(exc), parent=parent)
            return
        today = datetime.now(BEIJING).date()
        week = teaching_week(incoming, today)
        courses = incoming["courses"]
        frame = self._open(parent, "课表导入预览")
        ttk.Label(frame, text=(
            f"第 1 周周一  {incoming['semester_start_monday']}\n"
            f"今天  {'第 ' + str(week) + ' 周' if week else '不在教学周内'}\n"
            f"课程名称 {len({c['name'] for c in courses})} 个，长期排课 {len(courses)} 条，"
            f"单日安排 {len(incoming['overrides'])} 条"
        ), justify="left").pack(anchor="w", pady=(0, 8))
        clear = tk.BooleanVar(master=frame, value=False)
        if schedule.get("courses") or schedule.get("overrides"):
            for label, value in (("替换已导入课程，保留手动课程与单日调整", False),
                                 ("清空全部旧课表重新导入", True)):
                ttk.Radiobutton(frame, text=label, variable=clear, value=value).pack(anchor="w", pady=2)
        ttk.Button(frame, text="确认导入", command=lambda: self._save(
            parent, lambda current: import_schedule(current, incoming, replace_all=clear.get())
        )).pack(anchor="e", pady=(10, 0))

    @staticmethod
    def _table(frame: ttk.Frame, columns: list[tuple[str, int]], count: int) -> ttk.Treeview:
        names = [name for name, _ in columns]
        # 表格展示全部行，由页面滚动容器共同滚动。
        tree = ttk.Treeview(frame, columns=names, show="headings", height=max(1, count), selectmode="browse")
        for name, width in columns:
            tree.heading(name, text=name)
            tree.column(name, width=width, minwidth=38)
        tree.pack(fill="x", pady=(4, 8))
        return tree

    def render(self, frame: ttk.Frame, parent: tk.Misc, schedule: Data, warning: str = "", *, preserve: bool = False) -> None:
        offset = self.page_scroll.position if preserve and self.page_scroll is not None else 0.0
        pane = self.page_scroll = ScrollFrame(frame)
        pane.pack(fill="both", expand=True)
        wheel_host(frame, pane.canvas)
        body = pane.body
        today = datetime.now(BEIJING).date()
        start = schedule.get("semester_start_monday")
        week = teaching_week(schedule, today)
        heading = f"第 1 周周一 {start}" if start else "尚未设置学期"
        if week:
            heading += f" · 第 {week} 周"
        elif start:
            heading += " · 非教学周"
        header = card_frame(body, emphasis=True)
        line = ttk.Frame(header, style="Surface.TFrame")
        line.pack(fill="x")
        ttk.Label(line, text=heading, style="CardTitle.TLabel").pack(side="left")
        if self.update is None:
            ttk.Label(line, text="课表暂不可编辑", style="Badge.TLabel").pack(side="right")
        if warning:
            wrapped_label(header, warning, style="CardMeta.TLabel").pack(fill="x", pady=(5, 0))
        if self.update is not None:
            controls = ttk.Frame(header, style="Surface.TFrame")
            controls.pack(anchor="w", pady=(7, 4))
            for name, run in (
                ("导入课表…", lambda: self.import_file(parent, schedule)),
                ("设置第 1 周周一", lambda: self._semester(parent, start, today)),
                ("+ 新增课程", lambda: self._course(parent, {}, schedule)),
                ("+ 单日加课", lambda: self._add_once(parent, today)),
            ):
                style = "Primary.TButton" if name == "导入课表…" else "TButton"
                ttk.Button(controls, text=name, style=style, command=run).pack(side="left", padx=(0, 6))
        courses = {c["id"]: c for c in schedule.get("courses", [])}
        ttk.Label(body, text=f"长期课程（{len(courses)} 门）", style="SectionHeading.TLabel").pack(anchor="w")
        long = self._table(body, [("课程", 180), ("星期", 50), ("时间", 100), ("周次", 90), ("教室", 110), ("教师", 90)],
                           len(courses))
        for course in sorted(courses.values(), key=lambda c: (c["weekday"], c["start_time"], c["name"])):
            week_type = course["week_type"]
            labels = {"all": "每周", "odd": "单周", "even": "双周"}
            pattern = labels[week_type] if isinstance(week_type, str) else ",".join(map(str, week_type))
            long.insert("", "end", iid=course["id"], values=(
                single_line(course["name"]), f"周{'一二三四五六日'[course['weekday'] - 1]}",
                f"{course['start_time']}-{course['end_time']}", f"{course['start_week']}-{course['end_week']} {pattern}",
                single_line(course["room"]), single_line(course["teacher"]),
            ))

        def show_long() -> None:
            if long.selection():
                self._course(parent, courses[long.selection()[0]], schedule)

        long.bind("<Double-1>", lambda _: show_long())
        long.bind("<Return>", lambda _: show_long())
        course_actions = ttk.Frame(body)
        course_actions.pack(anchor="w")
        ttk.Button(course_actions, text="课程详情", command=show_long).pack(side="left")
        if self.update is not None:
            ttk.Button(course_actions, text="调整某天课程", command=lambda: self._choose_occurrence(
                parent, schedule, long.selection(), today
            )).pack(side="left", padx=6)
            ttk.Button(course_actions, text="删除课程", style="Danger.TButton", command=lambda: self._delete(
                parent, "courses", long.selection()
            )).pack(side="left", padx=6)
        overrides = {a["id"]: a for a in schedule.get("overrides", [])}
        ttk.Label(body, text=f"单日调整（{len(overrides)} 条）", style="SectionHeading.TLabel").pack(anchor="w", pady=(12, 0))
        once = self._table(body, [("课程", 175), ("调整", 60), ("日期", 115), ("时间", 105), ("教室", 110), ("备注", 130)],
                           len(overrides))
        for item in sorted(overrides.values(), key=lambda a: a["date"]):
            linked = courses.get(item.get("course_id"), {})
            times = [item.get(k, linked.get(k, "")) for k in ("start_time", "end_time")]
            once.insert("", "end", iid=item["id"], values=(
                single_line(item.get("name", linked.get("name", "原课程已移除"))), ACTIONS[item["action"]], item["date"],
                "-".join(times) if all(times) else "", single_line(item.get("room", linked.get("room", ""))),
                single_line(item.get("note", "")),
            ))

        def show_once() -> None:
            if once.selection():
                item = overrides[once.selection()[0]]
                course = courses.get(item.get("course_id"), {})
                self._details(parent, {**course, **item}, f"{item['date']} · {ACTIONS[item['action']]}")

        once.bind("<Double-1>", lambda _: show_once())
        once.bind("<Return>", lambda _: show_once())
        once_actions = ttk.Frame(body)
        once_actions.pack(anchor="w", pady=(0, 8))
        ttk.Button(once_actions, text="调整详情", command=show_once).pack(side="left")
        if self.update is not None:
            ttk.Button(once_actions, text="删除调整", style="Danger.TButton", command=lambda: self._delete(
                parent, "overrides", once.selection()
            )).pack(side="left", padx=6)
        pane.scroll_to(offset)

    def _semester(self, parent: tk.Misc, start: str | None, today: date) -> None:
        self._form(parent, "设置第 1 周周一", [("semester_start_monday", "周一日期", start or today - timedelta(days=today.weekday()))],
                   lambda data, values: {**data, **values}, hint="日期格式 YYYY-MM-DD。长期课程按教学周重新计算。")

    def _choose_occurrence(self, parent: tk.Misc, schedule: Data, selected: tuple[str, ...], today: date) -> None:
        if not selected:
            return
        self.choosing_file = True
        try:
            value = simpledialog.askstring("调整某天课程", "输入上课日期（YYYY-MM-DD）",
                                           initialvalue=today.isoformat(), parent=parent)
        finally:
            self.choosing_file = False
        if not value:
            return
        try:
            day = date.fromisoformat(value.strip())
        except ValueError:
            messagebox.showinfo("日期格式", "请输入 YYYY-MM-DD 格式的日期。", parent=parent)
            return
        course = next((c for c in courses_for_day(schedule, day) if c["id"] == selected[0]), None)
        if course is None:
            messagebox.showinfo("该日没有这门课", "请选择这门课程实际排课的日期。", parent=parent)
            return
        self.occurrence(parent, day, course)

    def _course(self, parent: tk.Misc, course: Data, schedule: Data) -> None:
        if self.update is None:
            self._details(parent, course, self._course_weeks(course))
            return
        choices = course.get("week_type", "all")
        if isinstance(choices, list):
            choices = ",".join(map(str, choices))
        defaults = {"weekday": 1, "start_node": 1, "step": 1, "start_week": 1,
                    "end_week": schedule.get("max_weeks", 20), "week_type": choices}
        field_labels = [
            ("name", "课程名称"), ("weekday", "星期（1–7）"), ("start_time", "开始时间"), ("end_time", "结束时间"),
            ("start_node", "起始节次"), ("step", "连续节数"), ("start_week", "起始周"), ("end_week", "结束周"),
            ("week_type", "周次类型"), *TEXT_FIELDS,
        ]
        fields = [(key, label, choices if key == "week_type" else course.get(key, defaults.get(key, "")))
                  for key, label in field_labels]

        def save(data: Data, values: dict[str, str]) -> Data:
            item = {**course, **values}
            item.pop("updated_at", None)
            for key in ("weekday", "start_node", "step", "start_week", "end_week"):
                try:
                    item[key] = int(values[key])
                except ValueError:
                    raise ValueError("星期、节次和周次请输入整数") from None
            if values["week_type"] not in ("all", "odd", "even"):
                try:
                    item["week_type"] = [int(w) for w in values["week_type"].replace("，", ",").split(",")]
                except ValueError:
                    raise ValueError("周次类型请输入 all、odd、even 或用逗号分隔的周次") from None
            course_update = normalize_course(item)
            updated = self._replace(data, "courses", course_update)
            updated["max_weeks"] = max(data["max_weeks"], course_update["end_week"])
            return updated

        self._form(parent, "编辑课程" if course else "新增课程", fields, save,
                   hint="时间格式 HH:MM。周次类型可填 all、odd、even，或用逗号分隔具体周次。结束周超出当前学期时会延长课表。")

    @staticmethod
    def _course_weeks(course: Data) -> str:
        kind = course["week_type"]
        pattern = {"all": "每周", "odd": "单周", "even": "双周"}.get(kind, "") if isinstance(kind, str) else ", ".join(map(str, kind))
        return f"周{'一二三四五六日'[course['weekday'] - 1]} · 第 {course['start_week']}-{course['end_week']} 周 · {pattern}"

    def _details(self, parent: tk.Misc, course: Data, subtitle: str) -> None:
        frame = self._open(parent, course.get("name", "课程详情"), scroll=True)
        card = card_frame(frame, emphasis=True)
        wrapped_label(card, subtitle, style="CardTitle.TLabel").pack(fill="x")
        for label, value in (
            ("课程", course.get("name")),
            ("时间", f"{course['start_time']}-{course['end_time']}" if course.get("start_time") and course.get("end_time") else ""),
            *((label, course.get(key)) for key, label in TEXT_FIELDS),
        ):
            if value:
                wrapped_label(card, f"{label}  {value}").pack(fill="x", pady=3)
        ttk.Button(card, text="关闭", command=self.close).pack(anchor="e", pady=(8, 0))

    def _add_once(self, parent: tk.Misc, day: date, prior: Data | None = None) -> None:
        current = prior or {}
        labels = [("date", "日期"), ("name", "课程名称"), ("start_time", "开始时间"),
                  ("end_time", "结束时间"), *TEXT_FIELDS]
        fields = [(key, label, current.get(key, day.isoformat() if key == "date" else "")) for key, label in labels]
        meta = {k: current[k] for k in ("id", "source") if k in current}
        self._form(parent, "编辑单日加课" if prior else "新增单日加课", fields,
                   lambda data, values: self._replace(data, "overrides", normalize_override(
                       {**meta, **values, "action": "add"}
                   )))

    def occurrence(self, parent: tk.Misc, day: date, course: Data) -> None:
        if self.update is None:
            text = f"{day.isoformat()} · {'停课 · ' if course.get('cancelled') else ''}请在采集电脑维护课表"
            self._details(parent, course, text)
            return
        if course.get("override_action") == "add":
            self._add_once(parent, day, course)
            return
        ids = {"date": day.isoformat(), "course_id": course["id"]}
        if course.get("override_id"):
            ids["id"] = course["override_id"]

        def cancel(data: Data) -> Data:
            return self._replace(data, "overrides", normalize_override({**ids, "action": "cancel"}))

        def restore(data: Data) -> Data:
            return {**data, "overrides": [v for v in data["overrides"] if v["id"] != ids["id"]]}

        actions = [("本次停课", cancel)] if not course.get("cancelled") else []
        if "id" in ids:
            actions.append(("恢复原课程", restore))
        fields = [(key, label, course.get(key, "")) for key, label in [
            ("start_time", "开始时间"), ("end_time", "结束时间"), ("room", "教室"), ("note", "备注"),
        ]]
        self._form(parent, f"仅改这一次 · {course['name']}", fields,
                   lambda data, values: self._replace(data, "overrides", normalize_override(
                       {**ids, **values, "action": "modify"}
                   )), hint=f"{day.isoformat()}  {course.get('teacher', '')}", actions=actions)

    @staticmethod
    def _replace(data: Data, field: str, item: Data) -> Data:
        return {**data, field: [*(row for row in data[field] if row["id"] != item["id"]), item]}

    def _delete(self, parent: tk.Misc, field: str, selected: tuple[str, ...]) -> None:
        if not selected:
            return
        key = selected[0]
        message = "删除该课程及其单日调整？" if field == "courses" else "删除该条单日调整？"
        if not messagebox.askyesno("删除课表记录", message, parent=parent):
            return

        def delete(data: Data) -> Data:
            changed = {**data, field: [row for row in data[field] if row["id"] != key]}
            if field == "courses":
                changed["overrides"] = [row for row in data["overrides"] if row.get("course_id") != key]
            return changed

        self._save(parent, delete)
