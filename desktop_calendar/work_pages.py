"""工作台日报与事项视图，以及列表来源到待生成队列的入口。"""
from __future__ import annotations

import tkinter as tk
import webbrowser
from datetime import datetime
from tkinter import ttk
from urllib.parse import urlsplit

from work_content import (
    LINK, QUEUE_STATUS, SHANGHAI, Data, date_text, instant, mapping, reader_text,
    records, report_notices, source_status, source_text, weather_text,
)
from monitor_data import (
    CHANNELS, MODEL_NAMES, MODEL_SOURCE, REASONS, Incident, batch_records, code_from, count_of, incident_records,
    latest_sources, push_code, push_time, source_name,
)
from work_theme import ScrollFrame, card_frame, single_line, wheel_host, wrapped_label


def queue_key(ref: Data) -> tuple[object, ...]:
    if ref.get("item_id"):
        return (str(ref["item_id"]), str(ref.get("item_revision", ref.get("source_revision"))))
    return ref.get("slot"), ref.get("source_kind"), ref.get("index"), ref.get("report_hash")


def _source_reference(reference: Data | None) -> bool:
    if not reference:
        return False
    if "item_id" in reference:
        return bool(reference["item_id"]) and type(reference.get("item_revision")) is int
    return (
        bool(reference.get("slot") and reference.get("report_hash"))
        and reference.get("source_kind") in ("notices", "email_items")
        and type(reference.get("index")) is int
    )


def _http_links(*parts: str) -> list[str]:
    links = {}
    for part in parts:
        for match in LINK.finditer(part):
            url = match[0].rstrip(".,;)]")
            try:
                if urlsplit(url).hostname:
                    links[url] = None
            except ValueError:
                continue
    return list(links)


def _heading(parent: tk.Misc, title: str, badge: str = "", tone: str = "") -> None:
    row = ttk.Frame(parent, style="Surface.TFrame")
    row.pack(fill="x")
    row.columnconfigure(0, weight=1)
    wrapped_label(row, title, style="CardTitle.TLabel").grid(row=0, column=0, sticky="ew")
    if badge:
        label_style = f"{tone}.Badge.TLabel" if tone else "Badge.TLabel"
        ttk.Label(row, text=badge, style=label_style).grid(row=0, column=1, sticky="ne", padx=(12, 0))


def _label(parent: tk.Misc, value: object, *, meta: bool = False) -> None:
    text = reader_text(value)
    if text:
        wrapped_label(parent, text, style="CardMeta.TLabel" if meta else "Card.TLabel").pack(fill="x", pady=(4, 0))


def _badge(parent: tk.Misc, text: str, tone: str = "") -> None:
    style = f"{tone}.Badge.TLabel" if tone else "Badge.TLabel"
    ttk.Label(parent, text=text, style=style).pack(side="left", padx=(0, 6))


def _status_tone(status: object) -> str:
    if status in ("ok", "success", "complete", "completed", "成功"):
        return "Good"
    if status in ("partial", "failed", "stale", "error", "unavailable", "部分完成", "失败"):
        return "Warning"
    if status in ("pending", "queued", "processing"):
        return "Accent"
    return ""


def _adjacent_report(rows: list[Data], index: int, direction: int) -> str | None:
    date_key = str(rows[index]["slot"])[:10]
    stop = len(rows) if direction > 0 else -1
    return next((str(rows[i]["slot"]) for i in range(index + direction, stop, direction)
                 if str(rows[i]["slot"])[:10] != date_key), None)


def _monitor_time(value: object, empty: str = "暂无记录") -> str:
    when = instant(value)
    return when.strftime("%Y-%m-%d %H:%M") if when else empty


class WorkPagesMixin:
    """复用工作台的后台读取、详情入口和带版本校验的队列提交。"""

    _page_scroll: ScrollFrame | None = None
    _page_result: tuple[str, Data] | None = None
    _items_search: str = ""
    _only_abnormal: bool = False
    _expanded_report: str | None = None
    assistants_enabled: bool | None = None
    generation_enabled: bool | None = None

    def generation_unavailable_reason(self) -> str:
        if self.generation_enabled is False or self.assistants_enabled is False:
            return "启用聊天助手的四批处理后可提交生成请求。"
        return ""

    def assistant_empty_message(self, content: str) -> str:
        if self.assistants_enabled:
            return f"暂无{content}。运行已配置的聊天或邮件助手后，记录会自动出现在这里。"
        return (f"暂无{content}。当前处于纯本地月历模式。"
                "如需使用此功能，请按 README 配置并运行聊天或邮件 AI 助手。")

    def _page_offset(self, preserve: bool) -> float:
        pane = self._page_scroll
        return pane.canvas.yview()[0] if preserve and pane is not None and pane.winfo_exists() else 0.0

    def _page_cards(self) -> ScrollFrame:
        pane = ScrollFrame(self.view)
        pane.pack(fill="both", expand=True)
        wheel_host(self.view, pane.canvas)
        self._page_scroll = pane
        return pane

    def _report_navigation(self, result: Data) -> None:
        slot = result.get("slot")
        report = mapping(mapping(result.get("data")).get("report"))
        archive = [row for row in records(result.get("reports")) if row.get("slot")]
        if slot and all(row["slot"] != slot for row in archive):
            archive.append({**report, "slot": slot})
        archive.sort(key=lambda row: str(row["slot"])[:10], reverse=True)
        navigation = ttk.Frame(self.view, style="Surface.TFrame", padding=7)
        navigation.pack(fill="x", pady=(0, 8))
        navigation.columnconfigure(1, weight=1)
        index = next((i for i, row in enumerate(archive) if row["slot"] == slot), None)
        for column, (label, direction) in ((0, ("‹ 前一日", 1)), (2, ("后一日 ›", -1))):
            target = _adjacent_report(archive, index, direction) if index is not None else None
            button = ttk.Button(navigation, text=label, command=lambda key=target: self.open("report", key))
            button.grid(row=0, column=column, padx=3)
            if target is None:
                button.state(["disabled"])
        labels = [f"{date_text(row.get('window_end') or row.get('window_start'), '日期暂无')} · {row['slot']}"
                  for row in archive]
        picker = ttk.Combobox(navigation, values=labels, state="readonly", width=32)
        picker.grid(row=0, column=1, sticky="ew", padx=3)
        if index is not None:
            picker.current(index)
        picker.bind("<<ComboboxSelected>>", lambda _: self.open("report", archive[picker.current()]["slot"])
                  if picker.current() >= 0 else None)
        ttk.Button(navigation, text="最新", style="Primary.TButton", command=lambda: self.open("reports")).grid(
            row=0, column=3, padx=3,
        )

    def _render_reports(self, result: Data, preserve: bool) -> None:
        offset = self._page_offset(preserve)
        self._page_result = "reports", result
        self._clear_view()
        self._report_navigation(result)
        pane = self._page_cards()
        data = mapping(result.get("data"))
        report = mapping(data.get("report"))
        if result.get("reports_error"):
            _label(card_frame(pane.body), f"日报归档列表暂不可用。{result['reports_error']}")
        if result.get("report_error"):
            card = card_frame(pane.body)
            _label(card, f"这份日报暂时打不开。{result['report_error']}")
            ttk.Button(card, text="重试这份日报", command=self._load).pack(anchor="e", pady=(6, 0))
            return
        if not report:
            _label(card_frame(pane.body), self.assistant_empty_message("日报"), meta=True)
            return
        self._report_summary(pane.body, report)
        notices = report_notices(report, data.get("report_hash"))
        if not notices:
            _label(card_frame(pane.body), "本期暂无通知。", meta=True)
        for notice, reference in notices:
            self._notice_row(pane.body, notice, reference, queue_error=bool(result.get("queue_error")))
        supplements = records(data.get("supplements"))
        self._report_checks(pane.body, report, supplements)
        ttk.Label(self.view, text=f"共 {len(notices)} 条通知", style="Meta.TLabel").pack(anchor="w", pady=(5, 0))
        pane.scroll_to(offset)

    def _report_summary(self, pane: tk.Misc, report: Data) -> None:
        card = card_frame(pane, emphasis=True)
        stamp = report.get("window_end") or report.get("window_start")
        when = instant(stamp)
        day = when.date().isoformat() if when else str(report.get("slot") or "")[:10]
        complete = bool(report.get("complete"))
        _heading(card, f"{day} · 日报汇总" if day else "日报汇总",
                 "采集覆盖完整" if complete else "部分来源待核查", "Good" if complete else "Warning")
        channels = ttk.Frame(card, style="Surface.TFrame")
        channels.pack(fill="x", pady=(5, 0))
        sources = records(report.get("source_overview"))
        mail = mapping(report.get("mail_overview"))
        if sources:
            _badge(channels, f"群聊 {len(sources)} 个来源")
        if mail.get("status"):
            _badge(channels, f"邮件 {source_status(mail['status'])}", _status_tone(mail["status"]))
        _label(card, weather_text(report.get("weather"), stamp), meta=True)
        if when and when.date() != datetime.now(SHANGHAI).date():
            _label(card, "正在查看历史日报。", meta=True)
        _label(card, f"覆盖消息 {date_text(report.get('window_start'), '暂无记录')} — "
                     f"{date_text(report.get('window_end'), '暂无记录')}", meta=True)
        _label(card, report.get("summary"))

    def _report_checks(self, pane: tk.Misc, report: Data, supplements: list[Data]) -> None:
        card = card_frame(pane)
        _heading(card, "来源概览与补充记录", f"{len(supplements)} 条补充")
        _label(card, report.get("partial_reasons"), meta=True)
        details: ttk.Frame | None = None
        slot = str(report.get("slot") or "")

        def toggle() -> None:
            nonlocal details
            if details is not None:
                details.destroy()
                details = None
                self._expanded_report = None
                control.configure(text="展开详细检查与补充")
                return
            details = ttk.Frame(card, style="Surface.TFrame")
            details.pack(fill="x", pady=(7, 0))
            self._expanded_report = slot
            control.configure(text="收起详细检查与补充")
            sources = records(report.get("source_overview"))
            mail = mapping(report.get("mail_overview"))
            for source in sources:
                _label(details, f"{source.get('name') or '消息来源'} · {source.get('count', '—')} 条 · "
                                f"{source_status(source.get('status'))}", meta=True)
                _label(details, source.get("summary"))
            if mail:
                _label(details, f"邮件检查 · 普通邮件 {mail.get('normal_count', '—')} · "
                                f"待处理 {mail.get('pending_count', '—')} · {source_status(mail.get('status'))}", meta=True)
                if "ads" in mail:
                    ads = mail["ads"]
                    _label(details, f"广告邮件 {str(ads) + ' 封' if isinstance(ads, int) else reader_text(ads) or '已归类'}")
            if not sources and not mail:
                _label(details, "这份日报未提供检查记录。", meta=True)
            maintenance = report.get("maintenance_lines") or []
            lines = list(dict.fromkeys(line for line in maintenance if isinstance(line, str) and line.strip()))
            _label(details, lines or "本期未提供完整故障诊断。日报的覆盖范围取决于本期采集结果。")
            for supplement in supplements:
                payload = mapping(supplement.get("payload"))
                more = card_frame(details)
                _heading(more, f"补充记录 · 写入于 {date_text(supplement.get('synced_at'), '暂无记录')}")
                _label(more, payload.get("summary"))
                _label(more, f"覆盖消息 {date_text(payload.get('window_start'), '暂无记录')} — "
                             f"{date_text(payload.get('window_end'), '暂无记录')}", meta=True)
                _label(more, payload.get("partial_reasons"), meta=True)
                for notice, reference in report_notices(payload, None):
                    self._notice_row(more, notice, reference, supplement=True)

        control = ttk.Button(card, text="展开详细检查与补充", command=toggle)
        control.pack(anchor="e", pady=(5, 0))
        if self._expanded_report == slot:
            toggle()

    def _items_filters(self, queue_count: int | None = None) -> tuple[tk.StringVar, tk.BooleanVar]:
        row = ttk.Frame(self.view, style="Surface.TFrame", padding=7)
        row.pack(fill="x", pady=(0, 8))
        for tab, label in (("items", "渠道与报错"),
                           ("queue", "待生成队列" if queue_count is None else f"待生成队列 ({queue_count})")):
            control = ttk.Button(row, text=label, style="Tab.TButton", command=lambda view=tab: self._set_items_tab(view))
            control.pack(side="left", padx=(0, 6))
            if tab == self.items_tab:
                control.state(["disabled"])
        search = tk.StringVar(master=row, value=self._items_search)
        abnormal = tk.BooleanVar(master=row, value=self._only_abnormal)
        ttk.Entry(row, textvariable=search, width=20).pack(side="right", padx=(6, 0))
        for label, value in (("仅看异常", True), ("全部记录", False)):
            ttk.Radiobutton(row, text=label, variable=abnormal, value=value).pack(side="right", padx=3)
        return search, abnormal

    def _set_items_tab(self, tab: str) -> None:
        self.items_tab = tab
        cached = self._page_result
        if cached and cached[0] == "items":
            self._render_items(cached[1], False)
        else:
            self._load()

    def _render_items(self, result: Data, preserve: bool) -> None:
        offset = self._page_offset(preserve)
        self._page_result = "items", result
        self._clear_view()
        queued = records(mapping(result.get("queue")).get("items"))
        query, abnormal = self._items_filters(None if result.get("queue_error") else len(queued))
        pane = self._page_cards()
        footer = ttk.Label(self.view, style="Meta.TLabel")
        footer.pack(anchor="w", pady=(5, 0))
        content = mapping(result.get("data"))
        meta = mapping(content.get("meta"))
        notifications = mapping(mapping(result.get("overview")).get("notifications"))
        recent = records(notifications.get("recent"))
        report_issues = records(result.get("monitor_reports"))
        incidents = incident_records(meta, queued, report_issues, recent)
        unavailable = (("data_error", "采集批次"), ("queue_error", "待生成队列"),
                       ("monitor_reports_error", "近期日报"), ("overview_error", "推送记录"))
        missing = [name for key, name in unavailable if result.get(key)]
        if not (batch_records(meta) or records(meta.get("local_sources")) or queued or recent or report_issues or missing):
            _label(card_frame(pane.body), self.assistant_empty_message("助手运行记录"), meta=True)
            return
        monitored = {source_name(row) for batch in batch_records(meta) for row in records(batch.get("sources"))}
        monitored.update(source_name(row) for row in records(meta.get("local_sources")))
        if not monitored.intersection(CHANNELS) and "采集批次" not in missing:
            missing.append("采集批次")
        if not notifications and "推送记录" not in missing:
            missing.append("推送记录")

        def draw() -> None:
            for child in pane.body.winfo_children():
                child.destroy()
            term = single_line(query.get()).casefold()
            quiet = abnormal.get()
            if self.items_tab == "queue":
                visible = [row for row in queued if term in self._queue_search_text(row)
                           and (not quiet or row.get("status") in {"failed", "stale"})]
                if result.get("queue_error"):
                    _label(card_frame(pane.body), "待生成队列暂不可用。", meta=True)
                for row in visible:
                    self._queue_card(pane.body, row)
                if not visible and not result.get("queue_error"):
                    _label(card_frame(pane.body), "没有匹配的队列记录。" if term or quiet else "暂无待生成请求。", meta=True)
                total = len(queued)
            else:
                queue_available = not result.get("queue_error")
                self._monitor_summary(pane.body, meta, queued, notifications, queue_available)
                self._monitor_channels(pane.body, meta)
                self._monitor_activity(pane.body, meta, queued, notifications, recent, queue_available)
                ttk.Label(pane.body, text="近期报错与异常", style="SectionHeading.TLabel").pack(
                    anchor="w", pady=(10, 6),
                )
                visible = [row for row in incidents if term in row.search_text and (not quiet or not row.pending)]
                if missing:
                    _label(card_frame(pane.body), "暂未取得" + "、".join(missing) + "，当前仅显示已取得的记录。", meta=True)
                for row in visible:
                    self._incident_card(pane.body, row)
                if not missing and not incidents and not term:
                    _heading(card_frame(pane.body), "近期助手运行暂无报错", "正常", "Good")
                elif not missing and not visible:
                    _label(card_frame(pane.body), "没有符合当前筛选的记录。", meta=True)
                total = len(incidents)
            footer.configure(text=f"显示 {len(visible)} 项 · 共 {total} 项" if term or quiet else f"共 {total} 项")

        def changed(*_: str) -> None:
            self._items_search, self._only_abnormal = query.get(), abnormal.get()
            draw()
            pane.scroll_to(0)

        traces = [(var, var.trace_add("write", changed)) for var in (query, abnormal)]

        def cleanup(event: tk.Event) -> None:
            if event.widget is pane:
                for var, token in traces:
                    try:
                        var.trace_remove("write", token)
                    except tk.TclError:
                        pass

        pane.bind("<Destroy>", cleanup, add="+")
        draw()
        pane.scroll_to(offset)

    @staticmethod
    def _monitor_summary(parent: tk.Misc, meta: Data, queued: list[Data], notifications: Data, queue_available: bool) -> None:
        batch = next(iter(batch_records(meta)), {})
        card = card_frame(parent, emphasis=True)
        rows = records(batch.get("sources"))
        covered = sum(any(source_name(row) == title for row in rows) and
                      all(row.get("status") == "ok" for row in rows if source_name(row) == title) for title in CHANNELS)
        recorded = sum(any(source_name(row) == title for row in rows) for title in CHANNELS)
        _heading(card, "运行总览", f"采集正常 {covered}/{recorded} 渠道" if recorded else "等待采集记录",
                 "Good" if recorded and covered == recorded else "Accent")
        stamp = _monitor_time(batch.get("scheduled_at") or batch.get("created_at"))
        _label(card, f"最近批次 {stamp} · 下批计划 {_monitor_time(meta.get('next_scheduled_at'), '暂无计划记录')}")
        times = meta.get("batch_times")
        if isinstance(times, (list, tuple)) and times:
            _label(card, "日常计划 " + " / ".join(map(str, times)), meta=True)
        attempts = notifications.get("attempts_today")
        quota = notifications.get("quota_limit")
        used = f"{attempts} / {quota}" if type(attempts) is int and type(quota) is int else (
            f"已尝试 {attempts} 次" if type(attempts) is int else "暂无记录")
        pending = sum(row.get("status") in {"queued", "processing", "failed"} for row in queued)
        queue_status = f"{pending} 项" if queue_available else "暂无记录"
        _label(card, f"今日推送配额 {used} · 待生成队列 {queue_status}", meta=True)

    def _monitor_channels(self, parent: tk.Misc, meta: Data) -> None:
        ttk.Label(parent, text="渠道状态监控", style="SectionHeading.TLabel").pack(anchor="w", pady=(2, 6))
        row = ttk.Frame(parent)
        row.pack(fill="x")
        cards = []
        batches = batch_records(meta)
        for title in CHANNELS:
            host = ttk.Frame(row)
            cards.append(host)
            card = card_frame(host)
            entries = latest_sources(meta, title)
            dangerous = next((entry for entry in entries if entry.get("status") not in
                              {"ok", "pending", "disabled", "skipped"}), None)
            pending = any(entry.get("status") == "pending" for entry in entries)
            reason = code_from(dangerous.get("error"), "collection_incomplete") if dangerous else ""
            if dangerous:
                status, tone = ("已离线" if reason == "wechat_offline" else "异常", "Danger")
            elif pending:
                partial = any(entry.get("error") == "history_incomplete" for entry in entries)
                status, tone = ("部分待补采" if partial else "待分析", "Warning")
                reason = "history_incomplete" if partial else "pending_analysis"
            else:
                checked = any(entry.get("status") == "ok" for entry in entries)
                status, tone = ("已检查", "Good") if checked else ("未启用", "") if entries else ("暂无记录", "")
            _heading(card, title, status, tone)
            history = entries + [entry for batch in batches for entry in records(batch.get("sources"))
                                 if source_name(entry) == title]
            dates = [stamp for entry in history if (stamp := instant(entry.get("collected_at"))) is not None]
            count = f"{sum(count_of(entry.get('pending_count')) for entry in entries)} 条" if entries else "暂无记录"
            _label(card, f"最近采集 {_monitor_time(max(dates).isoformat() if dates else None)} · 待处理 {count}", meta=True)
            if reason:
                _label(card, REASONS[reason], meta=True)

        current_columns = 0

        def layout(width: int) -> None:
            nonlocal current_columns
            columns = 3 if width >= 690 else 2 if width >= 470 else 1
            if columns == current_columns:
                return
            current_columns = columns
            for column in range(3):
                row.columnconfigure(column, weight=int(column < columns), uniform="channel" if column < columns else "")
            for index, host in enumerate(cards):
                host.grid(row=index // columns, column=index % columns, sticky="nsew", padx=(0, 5))

        layout(self.view.winfo_width())
        row.bind("<Configure>", lambda event: layout(event.width))

    @staticmethod
    def _monitor_activity(parent: tk.Misc, meta: Data, queued: list[Data], notifications: Data, recent: list[Data],
                          queue_available: bool) -> None:
        line = ttk.Frame(parent)
        line.pack(fill="x")
        pending = sum(row.get("status") in {"queued", "processing"} for row in queued)
        failed = sum(row.get("status") in {"failed", "stale"} for row in queued)
        queue_status = f"待处理 {pending} / 失败 {failed}" if queue_available else "暂无记录"
        for model in latest_sources(meta, MODEL_SOURCE):
            title = MODEL_NAMES.get(str(model.get("name")), "AI 模型")
            _badge(line, f"{title} {source_status(model.get('status'))}", _status_tone(model.get("status")))
        _badge(line, f"模型队列 · {queue_status}", "Warning" if failed else "")
        outcomes = (row for row in recent if row.get("status") == "sent" or push_code(row))
        last = max(outcomes, key=lambda row: stamp.timestamp() if (stamp := push_time(row)) else float("-inf"), default={})
        latest = "投递异常" if push_code(last) else "已送达" if last.get("status") == "sent" else "暂无投递结果"
        sends = notifications.get("sent_today")
        attempts = notifications.get("attempts_today")
        usage = f"今日已发 {sends} 次" if type(sends) is int else (
            f"今日已尝试 {attempts} 次" if type(attempts) is int else "今日次数暂无记录")
        _badge(line, f"Server酱推送 · {usage} · {latest}")

    def _incident_card(self, parent: tk.Misc, item: Incident) -> None:
        card = card_frame(parent)
        _heading(card, item.source, "待处理" if item.pending else "异常", "Warning" if item.pending else "Danger")
        stamp = _monitor_time(item.when.isoformat() if item.when else None)
        grouping = f" · 批次 {item.batch}" if item.batch else f" · 日报 {item.slot}" if item.slot else ""
        _label(card, f"{stamp}{grouping} · {item.code}", meta=True)
        _label(card, REASONS[item.code])
        if item.slot:
            ttk.Button(card, text="查看对应日报", command=lambda: self.open("report", item.slot)).pack(anchor="e", pady=(5, 0))
        elif item.queue:
            actions = ttk.Frame(card, style="Surface.TFrame")
            actions.pack(anchor="e", pady=(5, 0))
            ttk.Button(actions, text="查看队列", command=lambda: self._set_items_tab("queue")).pack(side="left")
            if item.candidate_id:
                ttk.Button(actions, text="查看关联建议", command=lambda: self._open_task(item.candidate_id, True)).pack(side="left", padx=(6, 0))

    @staticmethod
    def _queue_origin(row: Data) -> str:
        return "自动事项" if mapping(row.get("reference")).get("item_id") else "日报通知"

    def _queue_search_text(self, row: Data) -> str:
        raw = row.get("error_code") or row.get("last_error")
        status = row.get("status")
        code = ""
        if raw or status in {"failed", "stale"}:
            code = code_from(raw, "source_changed" if status == "stale" else "model_failed")
        return f"{single_line(row.get('notice_title'))} {self._queue_origin(row)} 模型 {code} {REASONS.get(code, '')}".casefold()

    def _queue_card(self, pane: tk.Misc, row: Data) -> None:
        card = card_frame(pane)
        status = row.get("status")
        _heading(card, single_line(row.get("notice_title")) or "通知标题暂不可用",
                 QUEUE_STATUS.get(status, "等待更新"), _status_tone(status))
        _label(card, f"{self._queue_origin(row)} · 加入时间 {_monitor_time(row.get('created_at'))}", meta=True)
        if error := row.get("error_code") or row.get("last_error"):
            detail = code_from(error, "source_changed" if status == "stale" else "model_failed")
            _label(card, f"上次处理错误码 {detail}", meta=True)
        if status == "stale":
            _label(card, "依据已有变化，请核对最新事项后重新设置。", meta=True)
        if row.get("candidate_id"):
            ttk.Button(card, text="查看关联建议", style="Primary.TButton",
                       command=lambda: self._open_task(row["candidate_id"], True)).pack(anchor="e", pady=(5, 0))

    def _notice_row(self, pane: tk.Misc, notice: Data, reference: Data | None, supplement: bool = False, *,
                    queue_error: bool = False) -> None:
        card = card_frame(pane)
        deadline = notice.get("deadline")
        duplicate, email = notice.get("possible_duplicate_of"), notice.get("is_email")
        title = single_line(notice.get("title")) or "完整通知"
        badge, tone = ("疑似重复", "Warning") if duplicate else (f"期限 {date_text(deadline)}", "Accent") if deadline else (
            ("邮件", "Accent") if email else ("", "")
        )
        _heading(card, title, badge, tone)
        sources = source_text(notice.get("sources"))
        meta = ttk.Frame(card, style="Surface.TFrame")
        meta.pack(fill="x", pady=(4, 0))
        channel = single_line(sources.splitlines()[0]) if sources else ""
        if not channel and badge != "邮件":
            channel = "邮件" if email else "群聊"
        if channel:
            _badge(meta, channel if len(channel) <= 24 else channel[:23] + "…")
        if email and channel != "邮件" and badge != "邮件":
            _badge(meta, "邮件", "Accent")
        if deadline and duplicate:
            _badge(meta, f"期限 {date_text(deadline)}", "Accent")
        if notice.get("is_backfill"):
            _badge(meta, "补采")
        if notice.get("received"):
            _badge(meta, f"收到 {date_text(notice['received'])}")
        elif notice.get("time"):
            _badge(meta, f"通知时间 {date_text(notice['time'])}")
        detail = reader_text(notice.get("detail") or notice.get("summary"))
        preview = single_line(detail)
        _label(card, preview if len(preview) <= 180 else f"{preview[:180]}…")
        action = reader_text(notice.get("action"))
        _label(card, action)
        for url in _http_links(detail, sources, action):
            link = wrapped_label(card, url, style="CardLink.TLabel")
            link.configure(cursor="hand2", takefocus=True)
            link.pack(fill="x", pady=(3, 0))
            link.bind("<Button-1>", lambda _, value=url: webbrowser.open(value))
            link.bind("<Return>", lambda _, value=url: webbrowser.open(value))
        controls = ttk.Frame(card, style="Surface.TFrame")
        controls.pack(anchor="e", pady=(6, 0))
        ttk.Button(controls, text="查看原文",
                   command=lambda: self._open_notice(notice, reference, supplement)).pack(side="left")
        if supplement:
            return
        queued = self.queue.get(queue_key(reference)) if reference is not None else None
        if queued:
            if queued.get("candidate_id"):
                ttk.Button(controls, text="查看关联建议", style="Primary.TButton",
                           command=lambda: self._open_task(queued["candidate_id"], True)).pack(side="left", padx=(6, 0))
            else:
                state = queued.get("status")
                ttk.Label(controls, text=QUEUE_STATUS.get(state, "已加入待生成队列"),
                          style=f"{_status_tone(state) or 'Accent'}.Badge.TLabel").pack(side="left", padx=(6, 0))
            return
        button = ttk.Button(controls, text="设置为任务", style="Primary.TButton",
                            command=lambda: self._queue_notice(reference))
        button.pack(side="left", padx=(6, 0))
        setup = self.generation_unavailable_reason()
        if self.read_only or setup or not _source_reference(reference) or queue_error:
            button.state(["disabled"])
            reason = ("本地数据暂不可用" if self.read_only else
                      setup if setup else
                      "未提供来源版本" if not _source_reference(reference)
                      else "待生成队列暂不可用")
            _label(card, reason, meta=True)

    def _queue_notice(self, reference: Data | None) -> None:
        if self.generation_unavailable_reason() or reference is None or not _source_reference(reference):
            return

        def stale() -> None:
            self.message.set("来源刚刚更新，请查看最新原文或完整依据。")

        self._mutate("/api/notice-task", reference, lambda _: self.message.set("已加入待生成队列。"),
                     self.message, conflict=stale, notice=True)

    def _refresh_page_queue(self) -> None:
        cached = self._page_result
        if cached is None or cached[0] != self.section or self._page_scroll is None or not self._page_scroll.winfo_exists():
            return
        section, result = cached
        if section == "reports":
            self._render_reports(result, True)
        elif section == "items":
            queue = mapping(result.get("queue"))
            rows = {row.get("id"): row for row in records(queue.get("items"))}
            rows.update({row["id"]: row for row in self.queue.values() if row.get("id")})
            queued = sorted(rows.values(), key=lambda row: (row.get("created_at") or 0, str(row.get("id"))), reverse=True)
            self._render_items({**result, "queue": {**queue, "items": queued}}, True)
