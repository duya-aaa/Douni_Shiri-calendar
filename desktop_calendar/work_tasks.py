"""工作台连续任务列表、选择与批量操作。"""
from __future__ import annotations

import tkinter as tk
from datetime import datetime, timedelta
from tkinter import messagebox, ttk
from typing import Callable

from glass_view import CELL_OUTSIDE, CONTROL, TEXT
from work_content import (
    SHANGHAI, TASK_STATUS, Data, candidate_conflict, date_text, deadline_input, instant, mapping, records, source_text,
)
from work_theme import LIST_RENDER_LIMIT, single_line, wheel_host

TASK_FILTERS = {"candidates": "待确认建议", "active": "待办", "overdue": "已逾期",
                "undated": "未定日期", "all": "全部 / 历史"}
TASK_ACTIONS = {"done": "标记完成", "doing": "设为进行中", "deadline": "设置截止时间…",
                "snooze": "暂停提醒 24h", "cancelled": "取消任务", "pending": "恢复为待办"}
CANDIDATE_ACTIONS = {"accept": "加入待办", "later": "稍后处理", "ignore": "忽略建议"}


def quick_deadlines(now: datetime, deadline: int | None = None) -> dict[str, int | None]:
    end = now.astimezone(SHANGHAI).replace(hour=23, minute=59, second=0, microsecond=0)
    original = instant(deadline)
    return {
        "今天 23:59": int(end.timestamp()),
        "明天 23:59": int((end + timedelta(days=1)).timestamp()),
        "本周日 23:59": int((end + timedelta(days=6 - end.weekday())).timestamp()),
        "+1 天": int(((original or end) + timedelta(days=1)).timestamp()),
        "清除期限": None,
    }


class WorkTasksMixin:
    def _task_filters(self) -> ttk.Frame:
        line = ttk.Frame(self.view)
        line.pack(fill="x", pady=(0, 8))
        tabs, tools = ttk.Frame(line), ttk.Frame(line)
        tabs.grid(row=0, column=0, sticky="w")
        tools.grid(row=0, column=1, sticky="e")
        line.columnconfigure(1, weight=1)
        self.task_buttons = {}
        for key, label in TASK_FILTERS.items():
            button = ttk.Button(tabs, text=label,
                                style="Tab.TButton", command=lambda view=key: self._set_task_filter(view))
            self.task_buttons[key] = button
            button.pack(side="left", padx=(0, 3))
            if key == self.task_filter or (self.task_filter == "day" and key == "active"):
                button.state(["disabled"])
            elif key == "candidates" and self.read_only:
                button.state(["disabled"])
        if self.task_day:
            ttk.Button(tabs, text=f"仅看 {self.task_day} ×", command=lambda: self._set_task_filter("active")).pack(
                side="left", padx=3
            )
        create = ttk.Button(tools, text="+ 新建任务", command=self._create_task, style="Primary.TButton")
        create.pack(side="right", padx=(5, 0))
        if self.read_only:
            create.state(["disabled"])
        ttk.Entry(tools, width=16, textvariable=self.task_query).pack(side="right")
        ttk.Label(tools, text="搜索", style="Meta.TLabel").pack(side="right", padx=(3, 4))

        def fit(event: tk.Event) -> None:
            stacked = tabs.winfo_reqwidth() + tools.winfo_reqwidth() + 8 > event.width
            tools.grid_configure(row=int(stacked), column=0 if stacked else 1, columnspan=2 if stacked else 1)

        line.bind("<Configure>", fit)
        self._paint_task_counts()
        return line

    def _paint_task_counts(self) -> None:
        counts = self._task_counts()
        for key, button in self.task_buttons.items():
            total = counts.get(key)
            label = TASK_FILTERS[key]
            button.configure(text=f"{label} {total}" if total is not None else label)

    def _task_counts(self) -> dict[str, int]:
        if self.get_state is not None:
            rows = self._snapshot_tasks(self.get_state())
        else:
            rows = list(self.saved_tasks.values())
        result = {view: self._task_rows(rows, view, None)["total"] for view in TASK_FILTERS if view != "candidates"}
        if self.candidate_count is not None:
            result["candidates"] = self.candidate_count
        return result

    def _set_task_filter(self, view: str) -> None:
        self.task_day = None
        self.task_filter = view
        self.task_default = False
        self._task_show_all = False
        self._load()

    def _show_all_tasks(self) -> None:
        if self.tree is None:
            return
        self._task_show_all = True
        self._fill_tasks(self.tree.selection(), self.tree.focus(), self.tree.yview()[0])

    def _render_tasks(self, data: Data, preserve: bool) -> None:
        checked = self.tree.selection() if preserve and self.tree is not None else ()
        focus = self.tree.focus() if preserve and self.tree is not None else ""
        offset = self.tree.yview()[0] if preserve and self.tree is not None else 0.0
        if not preserve or self.rendered_task_filter != self.task_filter:
            self._task_show_all = False
        self._task_result = data
        self._clear_view()
        self._task_filters()
        self.rendered_task_filter = self.task_filter
        bar = ttk.Frame(self.view, padding=(6, 5), style="Surface.TFrame")
        bar.pack(fill="x", pady=(0, 8))
        self.select_all = ttk.Button(bar, text="全选", command=self._toggle_all)
        self.select_all.pack(side="left")
        self.selection_text = tk.StringVar(master=bar)
        ttk.Label(bar, textvariable=self.selection_text, style="Meta.TLabel").pack(side="left", padx=7)
        self.actions = {}
        options = CANDIDATE_ACTIONS if self.task_filter == "candidates" else TASK_ACTIONS
        buttons = bar
        if self.task_filter != "candidates":
            buttons = ttk.Frame(self.view, padding=(6, 4), style="Surface.TFrame")
            buttons.pack(fill="x", before=bar, pady=(0, 3))
        for op, label in options.items():
            style = "Danger.TButton" if op in {"cancelled", "ignore"} else "Primary.TButton" if op in {"accept", "done"} else "TButton"
            button = ttk.Button(buttons, text=label, style=style, command=lambda key=op: self._batch(key))
            button.pack(side="left", padx=(0, 3))
            self.actions[op] = button
        self.detail_button = ttk.Button(bar, text="查看详情", command=self._open_selected)
        self.detail_button.pack(side="left")
        holder = ttk.Frame(self.view)
        holder.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(holder, columns=("check", "title", "state", "due", "source"),
                                 show="headings", selectmode="extended")
        scrollbar = ttk.Scrollbar(holder, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        wheel_host(self.view, self.tree)
        columns = (("check", "☐", 34, False), ("title", "事项", 290, True), ("state", "状态", 108, False),
                   ("due", "期限（北京）", 140, False), ("source", "来源", 130, True))
        for key, title, width, stretch in columns:
            self.tree.heading(key, text=title, command=self._toggle_all if key == "check" else "")
            self.tree.column(key, width=width, stretch=stretch, minwidth=min(75, width),
                             anchor="center" if key == "check" else "w")
        self.tree.bind("<Button-1>", self._check_click)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self._show_selection())
        self.tree.bind("<Double-1>", self._open_clicked)
        self.tree.bind("<Return>", lambda _: self._open_selected())
        self.tree.bind("<Control-a>", self._select_all_key)
        self.tree.bind("<Button-3>", self._task_menu)
        self.empty_tasks = ttk.Label(holder, style="Meta.TLabel", wraplength=540, justify="center")
        self.total_tasks = tk.StringVar(master=self.view)
        footer = ttk.Frame(self.view)
        footer.pack(fill="x", pady=(6, 0))
        self._task_footer = footer
        self.load_more_tasks = ttk.Button(self.view, style="Primary.TButton", command=self._show_all_tasks)
        ttk.Label(footer, textvariable=self.total_tasks, style="Meta.TLabel").pack(side="left")
        ttk.Label(footer, textvariable=self.batch_summary, style="Meta.TLabel", wraplength=420).pack(side="right")
        self.progress_bar = ttk.Progressbar(footer, length=90)
        self._fill_tasks(checked, focus, offset)

    def _fill_tasks(self, checked: tuple[str, ...] = (), focus: str = "", offset: float = 0.0) -> None:
        tree = self.tree
        candidate = self.task_filter == "candidates"
        search = single_line(self.task_query.get()).casefold()
        obsolete = set(tree.get_children())
        checked_set = set(checked)
        now_ts = datetime.now(SHANGHAI).timestamp()
        matched: list[tuple[Data, str, tuple[str, str, str, str, str]]] = []
        for task in records(self._task_result.get("items")):
            title = single_line(task.get("title")) or "未命名任务"
            source = single_line(source_text(task.get("sources")) or task.get("source"))
            if task.get("id") is None or search not in f"{title} {source}".casefold():
                continue
            key = str(task["id"])
            status = TASK_STATUS.get(task.get("status"), "待办")
            if candidate:
                snapshot = mapping(task.get("snapshot"))
                if candidate_conflict(task, {}) and task.get("conflict"):
                    status = "存在冲突"
                elif task.get("needs_review"):
                    status = "需要核对"
                elif task.get("target_task"):
                    status = "内容有变化" if snapshot.get("update_task_content") else "期限有变化"
                elif task.get("status") == "deferred":
                    status = "稍后处理"
                else:
                    status = "待确认"
                if snapshot.get("possible_duplicate_of"):
                    status += " · 疑似重复"
            elif task.get("snooze_until", 0) and task["snooze_until"] > now_ts:
                status += " · 提醒暂停"
            deadline = task.get("new_deadline" if candidate else "deadline")
            values = ("☑" if key in checked_set else "☐", title, status, date_text(deadline), source)
            matched.append((task, key, values))
        matched_total = len(matched)
        remaining = (
            0 if self.task_filter != "all" or getattr(self, "_task_show_all", False)
            else max(0, matched_total - LIST_RENDER_LIMIT)
        )
        visible = matched[:LIST_RENDER_LIMIT] if remaining else matched
        self.selected_tasks = {}
        for position, (task, key, values) in enumerate(visible):
            self.selected_tasks[key] = task
            if tree.exists(key):
                tree.item(key, values=values)
                if tree.index(key) != position:
                    tree.move(key, "", position)
                obsolete.discard(key)
            else:
                tree.insert("", position, iid=key, values=values)
        if obsolete:
            tree.delete(*obsolete)
        tree.selection_set([key for key in checked if key in self.selected_tasks])
        if focus in self.selected_tasks:
            tree.focus(focus)
        tree.yview_moveto(offset)
        total = len(self.selected_tasks)
        if remaining:
            self.load_more_tasks.configure(text=f"继续加载全部（剩余 {remaining} 项）")
            if not self.load_more_tasks.winfo_manager():
                self.load_more_tasks.pack(anchor="w", pady=(5, 0), before=self._task_footer)
            self.total_tasks.set(f"已显示 {total} / {matched_total} 项")
        else:
            self.load_more_tasks.pack_forget()
            self.total_tasks.set(f"共 {total} 项 · 已全量加载")
        if total:
            self.empty_tasks.place_forget()
        else:
            empty = (self.assistant_empty_message("待确认建议") if candidate else "当前列表暂无事项")
            self.empty_tasks.configure(text="没有符合筛选的事项" if search else empty)
            self.empty_tasks.place(relx=.5, rely=.46, anchor="center")
        self._show_selection()

    def _task_search_changed(self, *_: str) -> None:
        if self.section == "tasks" and self.tree is not None:
            self._fill_tasks(self.tree.selection())

    def _toggle_all(self) -> None:
        current = self.tree.get_children()
        if current and len(self.tree.selection()) == len(current):
            self.tree.selection_remove(current)
        else:
            self.tree.selection_set(current)
        self._show_selection()

    def _select_all_key(self, _: tk.Event) -> str:
        self.tree.selection_set(self.tree.get_children())
        self._show_selection()
        return "break"

    def _check_click(self, event: tk.Event) -> str | None:
        if self.tree.identify_region(event.x, event.y) == "cell" and self.tree.identify_column(event.x) == "#1":
            key = self.tree.identify_row(event.y)
            if key:
                self.tree.focus_set()
                self.tree.focus(key)
                self.tree.selection_toggle(key)
                self._show_selection()
                return "break"
        return None

    def _open_clicked(self, event: tk.Event) -> str | None:
        key = self.tree.identify_row(event.y)
        if key and self.tree.identify_column(event.x) != "#1":
            self._open_task(key, self.task_filter == "candidates")
            return "break"
        return None

    def _focused_key(self) -> str:
        selected = self.tree.selection()
        if len(selected) == 1:
            return selected[0]
        focus = self.tree.focus()
        return focus if not selected and focus in self.selected_tasks else ""

    def _open_selected(self) -> None:
        if key := self._focused_key():
            self._open_task(key, self.task_filter == "candidates")

    def _show_selection(self) -> None:
        if self.tree is None:
            return
        selected = set(self.tree.selection())
        for key in self._checked_art | selected:
            if self.tree.exists(key):
                self.tree.set(key, "check", "☑" if key in selected else "☐")
        self._checked_art = selected
        self.select_all.configure(text="取消全选" if selected and len(selected) == len(self.selected_tasks) else "全选")
        self.selection_text.set(f"已选 {len(selected)} 项" if selected else "勾选方框可批量操作，双击查看详情")
        if self.batch_progress:
            self.progress_bar.configure(maximum=self.batch_progress["total"],
                                        value=sum(self.batch_progress[name] for name in ("success", "conflict", "failure")))
            self.progress_bar.pack(side="right", padx=5)
        else:
            self.progress_bar.pack_forget()
        items = [self.selected_tasks[key] for key in selected if key in self.selected_tasks]
        labels = CANDIDATE_ACTIONS if self.task_filter == "candidates" else TASK_ACTIONS
        for op, button in self.actions.items():
            count = sum(self._can_batch(row, op) for row in items)
            enabled = bool(count) and not self.read_only and self.batch_progress is None
            button.state(["!disabled"] if enabled else ["disabled"])
            label = labels[op]
            button.configure(text=f"{label} ({count})" if count and op in {"accept", "later", "ignore", "done", "cancelled", "pending"} else label)
        self.detail_button.state(["!disabled"] if self._focused_key() else ["disabled"])

    @staticmethod
    def _can_batch(task: Data, op: str) -> bool:
        status = task.get("status")
        if op in CANDIDATE_ACTIONS:
            return status in {"pending", "deferred"}
        if op == "pending":
            return status in {"done", "cancelled"}
        return status in {"pending", "doing"} and not (op == "doing" and status == "doing")

    def _task_menu(self, event: tk.Event) -> None:
        key = self.tree.identify_row(event.y)
        if not key:
            return
        if key not in self.tree.selection():
            self.tree.selection_set(key)
        self.tree.focus(key)
        self._show_selection()
        menu = tk.Menu(self.tree, tearoff=False, background=CELL_OUTSIDE, foreground=TEXT, activebackground=CONTROL)
        menu.add_command(label="查看详情", command=lambda: self._open_task(key, self.task_filter == "candidates"))
        for op, button in self.actions.items():
            if "disabled" not in button.state():
                menu.add_command(label=button.cget("text"), command=lambda action=op: self._batch(action))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _batch(self, op: str) -> None:
        if self.read_only or self.batch_progress is not None or self.tree is None:
            return
        rows = [self.selected_tasks[key] for key in self.tree.selection()
                if self._can_batch(self.selected_tasks[key], op)]
        if not rows:
            return
        if op == "cancelled" and not messagebox.askyesno("取消任务", f"取消选中的 {len(rows)} 项任务？", parent=self.window):
            return
        if op == "deadline":
            self._batch_deadline(lambda deadline: self._submit_batch(rows, op, deadline))
        else:
            self._submit_batch(rows, op)

    def _batch_deadline(self, commit: Callable[[int | None], None]) -> None:
        pane = self._detail("批量设置截止时间")
        pane.add("输入北京时间 YYYY-MM-DD HH:MM，可留空清除期限。")
        form = self.detail_actions
        value = ttk.Entry(form, width=20)
        value.pack(side="left", padx=(0, 6))

        def use(deadline: int | None) -> None:
            self._close_detail()
            commit(deadline)

        def custom() -> None:
            try:
                deadline = deadline_input(value.get())
            except ValueError as exc:
                self.detail_message.set(str(exc))
            else:
                use(deadline)

        self._detail_button("应用", custom, form, writes=True)
        shortcuts = ttk.Frame(form.master)
        shortcuts.pack(fill="x", after=form, pady=6)
        for title, deadline in quick_deadlines(datetime.now(SHANGHAI)).items():
            if title != "+1 天":
                self._detail_button(title, lambda stamp=deadline: use(stamp), shortcuts, writes=True)
        value.bind("<Return>", lambda _: custom() if not self.read_only else None)
