"""拾日工作窗口和详情窗口共用的桌面配色。"""
from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from tkinter import ttk

from glass_view import (
    ACCENT, CELL, CELL_HOVER, CELL_OUTSIDE, CELL_RANGE, CONTROL, GREEN, MUTED, PALETTE, PANEL, PANEL_BORDER, SECONDARY, TEXT,
)

WHEEL_WIDGETS = (ttk.Treeview, tk.Text, tk.Canvas)
LIST_RENDER_LIMIT = 200


def wheel_host(container: tk.Misc, target: ttk.Treeview | tk.Text | tk.Canvas | None) -> None:
    """将容器内与滚动区域相邻的控件交给同一个滚动宿主。"""
    container._shiri_wheel_host = target


def _route_mousewheel(window: tk.Toplevel, event: tk.Event) -> str | None:
    if not event.delta:
        return None
    try:
        widget = window.winfo_containing(event.x_root, event.y_root)
    except KeyError:
        # Tk 自己创建的下拉菜单不在 Python 控件树中，留给它自己的绑定。
        return None
    owner = widget.winfo_toplevel() if widget is not None else None
    if not getattr(owner, "_shiri_wheel_installed", False):
        return "break"
    direction = -1 if event.delta > 0 else 1
    tested = set()
    while widget is not None:
        # 阅读窗的滚动条和 Text 是兄弟控件，Text 内嵌按钮则沿父级自然找到。
        alternate = getattr(widget, "_shiri_wheel_host", None) or getattr(widget, "text", None)
        for target in (widget, alternate):
            if not isinstance(target, WHEEL_WIDGETS) or target in tested or not target.winfo_exists():
                continue
            tested.add(target)
            first, last = target.yview()
            if (direction < 0 and first > 0) or (direction > 0 and last < 1):
                target.yview_scroll(direction, "units")
                return "break"
        if widget is owner:
            break
        widget = widget.master
    return "break"


def _install_mousewheel(window: tk.Toplevel) -> None:
    if getattr(window, "_shiri_wheel_installed", False):
        return
    window._shiri_wheel_installed = True
    tag = f"ShiriWheel:{window}"
    window.bind_class(tag, "<MouseWheel>", lambda event: _route_mousewheel(window, event))

    def tag_widget(widget: tk.Misc) -> None:
        if widget.winfo_toplevel() != window:
            return
        tags = widget.bindtags()
        if tag not in tags:
            # 抢在 Tk 类绑定前执行，原生 Text 和 Treeview 只滚动一次。
            widget.bindtags((tag, *tags))

    def tag_existing(widget: tk.Misc) -> None:
        tag_widget(widget)
        for child in widget.winfo_children():
            if child.winfo_toplevel() == window:
                tag_existing(child)

    def on_map(event: tk.Event) -> None:
        if isinstance(event.widget, tk.Misc):
            tag_widget(event.widget)

    def on_destroy(event: tk.Event) -> None:
        if event.widget is window:
            window.unbind_class(tag, "<MouseWheel>")

    tag_existing(window)
    window.bind("<Map>", on_map, add="+")
    window.bind("<Destroy>", on_destroy, add="+")


class ScrollFrame(ttk.Frame):
    """Canvas 提供统一的垂直滚动范围，内容宽度随窗口变化。"""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.canvas = tk.Canvas(self, background=PANEL, highlightthickness=0, yscrollincrement=24)
        scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.position = 0.0

        def moved(first: str, last: str) -> None:
            scrollbar.set(first, last)
            self.position = float(first)

        self.canvas.configure(yscrollcommand=moved)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = ttk.Frame(self.canvas, padding=(0, 0, 8, 0))
        embedded = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(embedded, width=event.width))
        self.body.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox(embedded)))
        wheel_host(self, self.canvas)

    def scroll_to(self, offset: float) -> None:
        if offset:
            self.update_idletasks()
        self.canvas.yview_moveto(offset)


def single_line(value: object) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def wrapped_label(parent: tk.Misc, text: str, *, style: str = "Card.TLabel") -> ttk.Label:
    label = ttk.Label(parent, text=text, style=style, justify="left", wraplength=560)
    label.bind("<Configure>", lambda event: label.configure(wraplength=max(1, event.width - 4)))
    return label


def card_frame(parent: tk.Misc, *, emphasis: bool = False) -> ttk.Frame:
    border = tk.Frame(parent, background=PANEL_BORDER, bd=0, highlightthickness=0)
    border.pack(fill="x", pady=(0, 8))
    if emphasis:
        strip = tk.Frame(border, background=ACCENT, bd=0, highlightthickness=0, width=3)
        strip.pack(side="left", fill="y", padx=(1, 0), pady=1)
    frame = ttk.Frame(border, style="Surface.TFrame", padding=(12, 9))
    frame.pack(side="left", fill="both", expand=True, padx=(1, 1), pady=1)
    return frame


def style_window(window: tk.Toplevel) -> None:
    _install_mousewheel(window)
    window.configure(background=PANEL)
    window.attributes("-alpha", 0.97)
    if sys.platform == "win32":
        caption_job = window.after_idle(lambda: _style_caption(window))
        window.bind("<Destroy>", lambda event: window.after_cancel(caption_job)
                    if event.widget is window else None, add="+")
    style = ttk.Style(window)
    if style.theme_use() == "shiri":
        return
    # clam 支持自绘输入框、表头与滚动条，可覆盖 Windows 系统主题的浅色底。
    if "shiri" not in style.theme_names():
        style.theme_create("shiri", parent="clam")
    style.theme_use("shiri")
    style.configure(".", font=("Microsoft YaHei UI", 10), background=PANEL, foreground=TEXT,
                    bordercolor=PANEL_BORDER, lightcolor=PANEL, darkcolor=PANEL,
                    focuscolor=ACCENT, troughcolor=PANEL, selectbackground=CELL_RANGE, selectforeground=TEXT)
    style.configure("Meta.TLabel", foreground=SECONDARY)
    style.configure("TButton", background=CONTROL, padding=(8, 4), borderwidth=1)
    style.map("TButton", background=[("disabled", CELL_OUTSIDE), ("pressed", CELL_RANGE), ("active", CELL_HOVER)],
              foreground=[("disabled", MUTED)], bordercolor=[("focus", ACCENT), ("active", ACCENT)])
    style.configure("Tab.TButton", padding=(14, 6))
    style.map("Tab.TButton", background=[("disabled", CELL_RANGE), ("active", CELL_HOVER)],
              foreground=[("disabled", ACCENT)], bordercolor=[("disabled", ACCENT)])
    style.configure("Primary.TButton", background=CELL_RANGE, bordercolor=ACCENT, foreground=TEXT)
    style.configure("Danger.TButton", foreground=PALETTE[0][1])
    style.configure("Surface.TFrame", background=CELL_OUTSIDE)
    style.configure("Card.TLabel", background=CELL_OUTSIDE, foreground=TEXT)
    style.configure("CardTitle.TLabel", background=CELL_OUTSIDE, foreground=TEXT,
                    font=("Microsoft YaHei UI", 11, "bold"))
    style.configure("CardMeta.TLabel", background=CELL_OUTSIDE, foreground=SECONDARY)
    style.configure("CardLink.TLabel", background=CELL_OUTSIDE, foreground=ACCENT,
                    font=("Microsoft YaHei UI", 10, "underline"))
    style.configure("SectionHeading.TLabel", foreground=SECONDARY, font=("Microsoft YaHei UI", 11, "bold"))
    style.configure("Badge.TLabel", background=CONTROL, foreground=SECONDARY, padding=(6, 2))
    style.configure("Accent.Badge.TLabel", background=CELL_RANGE, foreground=ACCENT)
    style.configure("Good.Badge.TLabel", foreground=GREEN)
    style.configure("Warning.Badge.TLabel", foreground=PALETTE[1][1])
    style.configure("Danger.Badge.TLabel", foreground=PALETTE[0][1])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, fieldbackground=CELL, background=CONTROL, foreground=TEXT,
                        insertcolor=TEXT, arrowcolor=SECONDARY, padding=4)
        style.map(name, fieldbackground=[("disabled", PANEL), ("readonly", CELL)],
                  foreground=[("disabled", MUTED), ("readonly", TEXT)], bordercolor=[("focus", ACCENT)])
    for option, value in (("background", CELL), ("foreground", TEXT),
                          ("selectBackground", CELL_RANGE), ("selectForeground", TEXT)):
        window.option_add("*TCombobox*Listbox." + option, value)
    style.configure("Treeview", background=CELL_OUTSIDE, fieldbackground=CELL_OUTSIDE, rowheight=32)
    style.map("Treeview", background=[("selected", CELL_RANGE)], foreground=[("selected", TEXT)])
    style.configure("Treeview.Heading", background=CONTROL, foreground=SECONDARY, padding=(6, 5))
    style.map("Treeview.Heading", background=[("active", CELL_HOVER)])
    style.configure("TScrollbar", background=CONTROL, arrowcolor=SECONDARY, arrowsize=12)
    style.map("TScrollbar", background=[("active", CELL_HOVER)])
    style.configure("TCheckbutton", indicatorbackground=CELL, indicatorforeground=ACCENT)
    style.map("TCheckbutton", background=[("active", PANEL)], foreground=[("disabled", MUTED)],
              indicatorbackground=[("selected", CELL_RANGE)])


def _style_caption(window: tk.Toplevel) -> None:
    if not window.winfo_exists():
        return
    hwnd = int(window.frame(), 0)
    attribute = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    attribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    # Windows 10 使用深色标题栏；支持自定义标题栏颜色的系统进一步匹配面板。
    for key, value in ((20, 1), (35, int.from_bytes(bytes.fromhex(PANEL[1:]), "little"))):
        color = ctypes.c_uint(value)
        attribute(hwnd, key, ctypes.byref(color), ctypes.sizeof(color))
