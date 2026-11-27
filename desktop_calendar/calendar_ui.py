from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
import threading
import tkinter as tk
from ctypes import wintypes as wt
from datetime import date, datetime, timedelta
from math import ceil
from pathlib import Path
from tkinter import font, messagebox, simpledialog
from typing import Any, Callable
import winreg

from schedule_store import courses_for_day, teaching_week
from glass_view import course_finish, course_is_finished
from glass_view import (
    ACCENT, BEIJING, CELL, CELL_HOVER, CELL_OUTSIDE, CELL_RANGE, CONTROL, GREEN, MUTED,
    PALETTE, PANEL, PANEL_BORDER, SECONDARY, TEXT, CalendarTask, blend, read_tasks, week_bars,
)

TRANSPARENT = "#f304bc"
STARTUP_NAME = "ShiriDesktopCalendar"
SETTINGS_KEY = r"Software\ShiriCalendar"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
MIN_WIDTH, MIN_HEIGHT = 520, 370
DEFAULT_WIDTH, DEFAULT_HEIGHT = 980, 660
SidebarRow = CalendarTask | dict[str, Any] | str

WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
GWL_EXSTYLE = -20
GA_ROOT = 2

WM_NULL = 0x0000
WM_NCDESTROY = 0x0082
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
NIN_BALLOONUSERCLICK = 0x0405
WM_TRAY = 0x8001
WM_TRAY_ACTION = 0x8002
WM_TRAY_STOP = 0x8003
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 16
MF_CHECKED = 0x0008
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x0002, 0x0100

LRESULT = ctypes.c_ssize_t
UINT_PTR = ctypes.c_size_t
SUBCLASSPROC = ctypes.WINFUNCTYPE(
    LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, UINT_PTR, UINT_PTR,
)


class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
        ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256), ("uTimeout", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
        ("guidItem", GUID), ("hBalloonIcon", wt.HICON),
    ]


class _TkThreadWinDLL(ctypes.WinDLL):
    # 保留 Win32 调用约定和 GIL。修改扩展样式可能同步进入 Tk 窗口过程。
    _func_flags_ = ctypes.WinDLL._func_flags_ | ctypes._FUNCFLAG_PYTHONAPI


def _win_functions() -> dict[str, Any]:
    user = ctypes.WinDLL("user32", use_last_error=True)
    tk_user = _TkThreadWinDLL("user32", handle=user._handle, use_last_error=True)
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    control = ctypes.WinDLL("comctl32", use_last_error=True)
    # 显式声明句柄和回调宽度，避免 64 位进程中的默认 int 截断。
    specs = (
        (user, "GetAncestor", wt.HWND, [wt.HWND, wt.UINT]),
        (user, "CreateWindowExW", wt.HWND, [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                            *([ctypes.c_int] * 4), wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]),
        (user, "DestroyWindow", wt.BOOL, [wt.HWND]),
        (user, "GetMessageW", ctypes.c_int, [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]),
        (user, "TranslateMessage", wt.BOOL, [ctypes.POINTER(wt.MSG)]),
        (user, "DispatchMessageW", LRESULT, [ctypes.POINTER(wt.MSG)]),
        (user, "GetWindowRect", wt.BOOL, [wt.HWND, ctypes.POINTER(wt.RECT)]),
        (user, "MonitorFromRect", wt.HANDLE, [ctypes.POINTER(wt.RECT), wt.DWORD]),
        (user, "GetMonitorInfoW", wt.BOOL, [wt.HANDLE, ctypes.POINTER(MonitorInfo)]),
        (user, "GetWindowLongW", wt.LONG, [wt.HWND, ctypes.c_int]),
        (tk_user, "SetWindowLongW", wt.LONG, [wt.HWND, ctypes.c_int, wt.LONG]),
        (user, "SetForegroundWindow", wt.BOOL, [wt.HWND]),
        (user, "SystemParametersInfoW", wt.BOOL, [wt.UINT, wt.UINT, wt.LPVOID, wt.UINT]),
        (user, "RegisterWindowMessageW", wt.UINT, [wt.LPCWSTR]),
        (user, "LoadIconW", wt.HICON, [wt.HINSTANCE, ctypes.c_void_p]),
        (user, "CreatePopupMenu", wt.HMENU, []),
        (user, "AppendMenuW", wt.BOOL, [wt.HMENU, wt.UINT, UINT_PTR, wt.LPCWSTR]),
        (user, "GetCursorPos", wt.BOOL, [ctypes.POINTER(wt.POINT)]),
        (user, "TrackPopupMenu", wt.BOOL, [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.LPVOID]),
        (user, "PostMessageW", wt.BOOL, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]),
        (user, "DestroyMenu", wt.BOOL, [wt.HMENU]),
        (shell, "Shell_NotifyIconW", wt.BOOL, [wt.DWORD, ctypes.POINTER(NotifyIconData)]),
        (control, "SetWindowSubclass", wt.BOOL, [wt.HWND, SUBCLASSPROC, UINT_PTR, UINT_PTR]),
        (control, "RemoveWindowSubclass", wt.BOOL, [wt.HWND, SUBCLASSPROC, UINT_PTR]),
        (control, "DefSubclassProc", LRESULT, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]),
    )
    functions = {}
    for library, name, result, arguments in specs:
        function = getattr(library, name)
        function.restype, function.argtypes = result, arguments
        functions[name] = function
    return functions


def _startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
            return bool(winreg.QueryValueEx(key, "StartWithWindows")[0])
    except FileNotFoundError:
        return True


def _load_bounds() -> tuple[int, int, int, int] | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "CalendarBounds")
        x, y, width, height = map(int, value.split(","))
        if all(-32768 <= item <= 32767 for item in (x, y, width, height)) and width > 0 and height > 0:
            return x, y, width, height
    except (OSError, AttributeError, ValueError):
        pass
    return None


def _save_bounds(bounds: tuple[int, int, int, int]) -> None:
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, access=winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "CalendarBounds", 0, winreg.REG_SZ, ",".join(map(str, bounds)))
    except OSError as exc:
        logging.warning("无法保存拾日月历位置和大小: %s", exc)


def _set_startup(enabled: bool) -> None:
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, access=winreg.KEY_SET_VALUE) as key:
        if enabled:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            if not pythonw.is_file():
                raise FileNotFoundError(f"找不到 Python 的窗口启动程序 {pythonw}")
            main = Path(__file__).resolve().with_name("main.py")
            command = subprocess.list2cmdline([str(pythonw.absolute()), str(main)])
            winreg.SetValueEx(key, STARTUP_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, STARTUP_NAME)
            except FileNotFoundError:
                pass


DESKTOP_MODE_ACTION = "进入桌面模式"


class Tray:
    def __init__(self, calendar_ui: CalendarUI, win: dict[str, Any]) -> None:
        self.ui, self.win = calendar_ui, win
        self.hwnd = 0
        self.ready = threading.Event()
        self.closing = threading.Event()
        self.error: OSError | None = None
        self.taskbar_created = win["RegisterWindowMessageW"]("TaskbarCreated")
        self.callback = SUBCLASSPROC(self._message)
        threading.Thread(target=self._run, name="shiri-tray", daemon=True).start()
        self.ready.wait()
        if self.error:
            raise self.error
        self.ui.root.bind("<Destroy>", self._shutdown, add="+")

    def _run(self) -> None:
        # 使用专用 Win32 窗口接收 Shell 消息，不在 Tk 的窗口过程里重入 Python。
        try:
            self.hwnd = self.win["CreateWindowExW"](0, "STATIC", self.ui.tray_name, 0x80000000,
                                                    0, 0, 0, 0, None, None, None, None)
            if not self.hwnd or not self.win["SetWindowSubclass"](self.hwnd, self.callback, 1, 0):
                raise OSError("无法创建拾日托盘消息窗口")
            self._add()
        except OSError as exc:
            self.error = exc
        finally:
            self.ready.set()
        try:
            message = wt.MSG()
            while not self.error and self.win["GetMessageW"](ctypes.byref(message), None, 0, 0) > 0:
                if message.message == WM_TRAY_STOP:
                    break
                if message.message == WM_TRAY_ACTION:
                    if message.lParam == WM_RBUTTONUP:
                        self._show_menu()
                    elif message.lParam == WM_LBUTTONUP:
                        self._on_ui(self.ui.show_from_tray)
                    elif message.lParam == NIN_BALLOONUSERCLICK:
                        self._on_ui(lambda: self.ui.open_work("overdue", None))
                else:
                    self.win["TranslateMessage"](ctypes.byref(message))
                    self.win["DispatchMessageW"](ctypes.byref(message))
        finally:
            if self.hwnd:
                self.win["DestroyWindow"](self.hwnd)

    def _on_ui(self, action: Callable[[], None]) -> None:
        if not self.closing.is_set():
            try:
                self.ui.root.after(0, action)
            except (tk.TclError, RuntimeError):
                if not self.closing.is_set():
                    logging.exception("托盘操作未能送达月历")

    def _shutdown(self, event: tk.Event) -> None:
        if event.widget is self.ui.root:
            self.closing.set()
            self.win["PostMessageW"](self.hwnd, WM_TRAY_STOP, 0, 0)

    def _data(self, flags: int = 0) -> NotifyIconData:
        data = NotifyIconData()
        data.cbSize = ctypes.sizeof(NotifyIconData)
        data.hWnd, data.uID, data.uFlags = self.hwnd, 1, flags
        return data

    def _add(self) -> None:
        data = self._data(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self.win["LoadIconW"](None, 32512)  # IDI_APPLICATION
        data.szTip = "拾日桌面月历"
        if not self.win["Shell_NotifyIconW"](NIM_ADD, ctypes.byref(data)):
            logging.warning("系统托盘暂未接收拾日图标")

    def notify(self, title: str, message: str) -> bool:
        data = self._data(NIF_INFO)
        # Windows 以 UTF-16 代码单元计数，截断后仍须保留字符串结束符。
        data.szInfoTitle = title.encode("utf-16-le")[:126].decode("utf-16-le", errors="ignore")
        data.szInfo = message.encode("utf-16-le")[:510].decode("utf-16-le", errors="ignore")
        data.dwInfoFlags = 1  # NIIF_INFO
        return bool(self.win["Shell_NotifyIconW"](NIM_MODIFY, ctypes.byref(data)))

    def _message(self, hwnd: int, message: int, wparam: int, lparam: int, subclass: int, ref: int) -> int:
        if message == WM_TRAY:
            self.win["PostMessageW"](hwnd, WM_TRAY_ACTION, 0, lparam)
            return 0
        if self.taskbar_created and message == self.taskbar_created:
            self._add()
        if message == WM_NCDESTROY:
            self.win["Shell_NotifyIconW"](NIM_DELETE, ctypes.byref(self._data()))
            self.win["RemoveWindowSubclass"](hwnd, self.callback, subclass)
        return self.win["DefSubclassProc"](hwnd, message, wparam, lparam)

    def _show_menu(self) -> None:
        items: list[tuple[str, Callable[[], None], int]] = [
            (DESKTOP_MODE_ACTION if self.ui.interactive else "进入交互模式", self.ui.toggle_interactive, 0),
            ("月历回到屏幕中央", self.ui.center_window, 0),
            ("工作台", lambda: self.ui.open_work("tasks", None), 0),
            ("导入课表…", lambda: self.ui.open_work("schedule_import", None), 0),
            ("管理课表…", lambda: self.ui.open_work("schedule", None), 0),
        ]
        if self.ui.startup is not None:
            items.append(("开机自动启动", self.ui.toggle_startup, MF_CHECKED if self.ui.startup else 0))
        items.append(("退出拾日", self.ui.root.destroy, 0))
        menu = self.win["CreatePopupMenu"]()
        if not menu:
            return
        try:
            for index, (label, _action, flags) in enumerate(items, 1):
                self.win["AppendMenuW"](menu, flags, index, label)
            point = wt.POINT()
            self.win["GetCursorPos"](ctypes.byref(point))
            # 先切换菜单所有者，点击别处可正常关闭托盘菜单。
            self.win["SetForegroundWindow"](self.hwnd)
            command = self.win["TrackPopupMenu"](menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, point.x, point.y, 0, self.hwnd, None)
            self.win["PostMessageW"](self.hwnd, WM_NULL, 0, 0)
        finally:
            self.win["DestroyMenu"](menu)
        if 1 <= command <= len(items):
            self._on_ui(items[command - 1][1])


class CalendarUI:
    def __init__(
        self, root: tk.Tk, open_work: Callable[[str, Any], None],
        get_data: Callable[[], dict[str, Any]], *, manage_startup: bool = True,
        on_task_action: Callable[[str, dict[str, Any], Callable[[str | None], None]], None] | None = None,
        tray_name: str = "ShiriCalendarTray",
    ) -> None:
        self.root, self.open_work, self.get_data = root, open_work, get_data
        self.on_task_action = on_task_action
        self.tray_name = tray_name
        self.win = _win_functions()
        self.interactive = False
        self.manage_startup = manage_startup
        self.startup = None
        self.startup_error = ""
        if manage_startup:
            try:
                self.startup = _startup_enabled()
            except OSError as exc:
                self.startup_error = "开机启动设置暂不可用"
                logging.warning("无法读取拾日开机启动设置: %s", exc)

        self.selected_day = datetime.now(BEIJING).date()
        self.month = self.selected_day.replace(day=1)
        self.follow_today = True
        self.clock_check: str | None = None
        self.resize_refresh: str | None = None
        self.hits: list[tuple[tuple[int, int, int, int], Callable[[], None]]] = []
        self.drag: tuple[str, int, int, tuple[int, int, int, int]] | None = None
        self.cells: dict[date, tuple[int, int, int, int]] = {}
        self.cell_art: dict[date, tuple[int, int, str, str]] = {}
        self.task_hits: list[tuple[tuple[int, int, int, int], CalendarTask]] = []
        self.row_art: list[tuple[tuple[int, int, int, int], int, tuple[int, ...]]] = []
        self.hover_day: date | None = None
        self.hover_row: int | None = None
        self.grid_drag: tuple[date, date] | None = None
        self.range_draft: tuple[date, date] | None = None
        self.range_box: tuple[int, int, int, int] | None = None
        self.editing: CalendarTask | None = None
        self.edit_color = PALETTE[3][1]
        self.busy = False
        self.pending_status: tuple[Any, str] | None = None
        self.feedback = ""
        self.sidebar_offset = 0
        self.sidebar_menu: tk.Menu | None = None
        self.window = tk.Toplevel(root, background=TRANSPARENT)
        self.window.withdraw()
        self.window.title("拾日桌面月历")
        self.window.overrideredirect(True)
        self.window.wm_attributes("-toolwindow", True, "-transparentcolor", TRANSPARENT)
        self.window.protocol("WM_DELETE_WINDOW", root.destroy)

        saved = _load_bounds()
        initial = self._fit_bounds(saved, self._work_area(saved)) if saved else self._centered_bounds()
        self.width, self.height = initial[2:]
        self._set_bounds(initial)

        self.fonts = {
            "heading": font.Font(root=root, family="Microsoft YaHei UI", weight="bold"),
            "date": font.Font(root=root, family="Microsoft YaHei UI", weight="bold"),
            "label": font.Font(root=root, family="Microsoft YaHei UI"),
            "small": font.Font(root=root, family="Microsoft YaHei UI"),
            "symbol": font.Font(root=root, family="Segoe UI Symbol"),
        }
        self.canvas = tk.Canvas(self.window, background=TRANSPARENT, highlightthickness=0, borderwidth=0)
        self.canvas.pack(fill="both", expand=True)
        self.vars: dict[str, tk.StringVar] = {}
        self.entries: dict[str, tk.Entry] = {}
        self.entry_items: dict[str, int] = {}
        self.entry_prompts = {
            "range": "+ 快速添加任务…",
            "title": "任务标题", "detail": "备注",
        }
        self.placeholders: set[str] = set()
        for name in self.entry_prompts:
            value = self.vars[name] = tk.StringVar(master=self.window)
            entry = self.entries[name] = tk.Entry(
                self.canvas, textvariable=value, background=CONTROL, foreground=TEXT, insertbackground=TEXT,
                selectbackground="#21788c", font=self.fonts["small"], relief="flat", borderwidth=0,
                highlightthickness=0, disabledbackground=CONTROL, disabledforeground=MUTED,
            )
            self.entry_items[name] = self.canvas.create_window(0, 0, window=entry, anchor="nw", state="hidden")
            entry.bind("<FocusIn>", lambda _event, key=name: self._entry_prompt(key, False))
            entry.bind("<FocusOut>", lambda _event, key=name: self._entry_prompt(key, True))
            entry.bind("<Return>", lambda _event, key=name: self._submit_entry(key))
            self._entry_prompt(name, True)
        self.canvas.bind("<Button-1>", self._click)
        self.canvas.bind("<Double-Button-1>", self._double_click)
        self.canvas.bind("<B1-Motion>", self._drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self._release_pointer)
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Leave>", self._leave)
        self.window.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Configure>", self._configure)
        self.window.bind("<Escape>", self._escape)

        self.window.update_idletasks()
        self.hwnd = self.win["GetAncestor"](self.window.winfo_id(), GA_ROOT)
        if not self.hwnd:
            raise OSError("无法获取拾日桌面月历的 Windows 窗口")
        self.tray = Tray(self, self.win)
        self.set_interactive(False)
        self.window.deiconify()
        self.window.update_idletasks()
        self._apply_window_style()

    def _work_area(self, bounds: tuple[int, int, int, int] | None = None) -> wt.RECT:
        if bounds is not None:
            x, y, width, height = bounds
            rect = wt.RECT(x, y, x + width, y + height)
            monitor = self.win["MonitorFromRect"](ctypes.byref(rect), 2)  # MONITOR_DEFAULTTONEAREST
            info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
            if monitor and self.win["GetMonitorInfoW"](monitor, ctypes.byref(info)):
                return info.work
        work = wt.RECT()
        if not self.win["SystemParametersInfoW"](0x0030, 0, ctypes.byref(work), 0):  # SPI_GETWORKAREA
            work.right, work.bottom = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        return work

    @staticmethod
    def _fit_bounds(bounds: tuple[int, int, int, int], work: wt.RECT) -> tuple[int, int, int, int]:
        x, y, width, height = bounds
        width = min(max(MIN_WIDTH, width), work.right - work.left)
        height = min(max(MIN_HEIGHT, height), work.bottom - work.top)
        return (
            min(max(work.left, x), work.right - width),
            min(max(work.top, y), work.bottom - height),
            width, height,
        )

    def _centered_bounds(self) -> tuple[int, int, int, int]:
        work = self._work_area()
        available_width, available_height = work.right - work.left, work.bottom - work.top
        scale = min(1.0, 0.8 * available_width / DEFAULT_WIDTH, 0.8 * available_height / DEFAULT_HEIGHT)
        width = min(max(MIN_WIDTH, round(DEFAULT_WIDTH * scale)), available_width)
        height = min(max(MIN_HEIGHT, round(DEFAULT_HEIGHT * scale)), available_height)
        return work.left + (available_width - width) // 2, work.top + (available_height - height) // 2, width, height

    def _bounds(self) -> tuple[int, int, int, int]:
        rect = wt.RECT()
        self.win["GetWindowRect"](self.hwnd, ctypes.byref(rect))
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top

    def _set_bounds(self, bounds: tuple[int, int, int, int]) -> None:
        x, y, width, height = bounds
        # Tk 的前导 + 以屏幕左上为原点，+-N 会保留左侧或上侧屏幕的绝对坐标。
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def center_window(self) -> None:
        bounds = self._centered_bounds()
        self._set_bounds(bounds)
        _save_bounds(bounds)

    def _configure(self, event: tk.Event) -> None:
        if event.width <= 1 or event.height <= 1 or (event.width, event.height) == (self.width, self.height):
            return
        self.width, self.height = event.width, event.height
        if self.resize_refresh is None:
            self.resize_refresh = self.window.after_idle(self._render_size)

    def _render_size(self) -> None:
        self.resize_refresh = None
        self.refresh()

    def toggle_startup(self) -> None:
        if not self.manage_startup:
            return
        enabled = not self.startup
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, SETTINGS_KEY, access=winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, "StartWithWindows", 0, winreg.REG_DWORD, int(enabled))
            self.startup = enabled
            _set_startup(enabled)
        except OSError as exc:
            self.startup_error = "开机启动设置未生效"
            self.refresh()
            messagebox.showerror("开机启动设置未生效", str(exc), parent=self.window)
            return
        self.startup_error = ""
        self.refresh()

    def notify(self, title: str, message: str) -> bool:
        return self.tray.notify(title, message)

    def toggle_interactive(self) -> None:
        self.set_interactive(not self.interactive)

    def show_from_tray(self) -> None:
        dialog = self.root.grab_current()
        if dialog is not None:
            popup = dialog.winfo_toplevel()
            popup.lift()
            popup.focus_force()
            return
        self.window.deiconify()
        self.set_interactive(True)

    def set_interactive(self, enabled: bool) -> None:
        if not enabled and self.drag is not None:
            self._end_drag(None)
        if not enabled:
            self.grid_drag = self.range_draft = None
            self.editing = None
            self.hover_day = self.hover_row = None
        self.interactive = enabled
        self.window.wm_attributes("-alpha", 0.89 if enabled else 0.83)
        self._apply_window_style()
        if enabled:
            self.canvas.focus_force()
        else:
            self.canvas.configure(cursor="")
        self.refresh()

    def _apply_window_style(self) -> None:
        style = self.win["GetWindowLongW"](self.hwnd, GWL_EXSTYLE) | WS_EX_LAYERED
        passthrough = WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        style = style & ~passthrough if self.interactive else style | passthrough
        self.win["SetWindowLongW"](self.hwnd, GWL_EXSTYLE, style)
        if self.interactive:
            self.window.lift()
        else:
            self.window.lower()

    def _escape(self, _event: tk.Event) -> str:
        if self.grid_drag is not None or self.range_draft is not None or self.editing is not None:
            self.grid_drag = self.range_draft = None
            self.editing = None
            self.feedback = ""
            self.canvas.focus_set()
            self.refresh()
        else:
            self.set_interactive(False)
        return "break"

    @staticmethod
    def _inside(rect: tuple[int, int, int, int], x: int, y: int) -> bool:
        left, top, right, bottom = rect
        return left <= x < right and top <= y < bottom

    def _action_at(self, x: int, y: int) -> Callable[[], None] | None:
        if self.interactive:
            for rect, action in reversed(self.hits):
                if self._inside(rect, x, y):
                    return action
        return None

    def _day_at(self, x: int, y: int, *, include_gaps: bool = False) -> date | None:
        gap = self.grid_gap if include_gaps else 0
        return next((day for day, (l, t, r, b) in self.cells.items()
                     if self._inside((l, t, r + gap, b + gap), x, y)), None)

    def _task_at(self, x: int, y: int) -> CalendarTask | None:
        return next((task for rect, task in self.task_hits if self._inside(rect, x, y)), None)

    def _click(self, event: tk.Event) -> None:
        if not self.interactive:
            return
        edge = self._resize_edge(event.x, event.y)
        if edge:
            self.drag = (edge, event.x_root, event.y_root, self._bounds())
            return
        action = self._action_at(event.x, event.y)
        day = self._day_at(event.x, event.y)
        if self.range_draft is not None and not (
            self.range_box and self._inside(self.range_box, event.x, event.y)
        ):
            self.range_draft = None
            self.canvas.focus_set()
            self.refresh()
        if action is not None:
            action()
        elif day is not None:
            if self._task_at(event.x, event.y):
                self._select_day(day)
            else:
                self.grid_drag = (day, day)
                self._draw_selection()
        elif event.y < self._header_height():
            self.drag = ("move", event.x_root, event.y_root, self._bounds())

    def _double_click(self, event: tk.Event) -> None:
        if not self.interactive:
            return
        task = self._task_at(event.x, event.y)
        if task is not None:
            day = self._day_at(event.x, event.y, include_gaps=True)
            if day is not None:
                self._select_day(day)
            self._begin_edit(task)
        else:
            self._click(event)

    def _release_pointer(self, _event: tk.Event) -> None:
        self._end_drag(None)
        if self.grid_drag is None:
            return
        first, last = self.grid_drag
        self.grid_drag = None
        self._select_day(first)
        if first != last:
            self._begin_add(min(first, last), max(first, last))

    def _set_hover(self, day: date | None, row: int | None) -> None:
        if day != self.hover_day:
            if self.hover_day in self.cell_art:
                cell, plus, fill, outline = self.cell_art[self.hover_day]
                self.canvas.itemconfigure(cell, fill=fill, outline=outline)
                self.canvas.itemconfigure(plus, state="hidden")
            if day in self.cell_art:
                cell, plus, _fill, outline = self.cell_art[day]
                self.canvas.itemconfigure(cell, fill=CELL_HOVER, outline=outline)
                self.canvas.itemconfigure(plus, state="normal")
            self.hover_day = day
        if row != self.hover_row:
            for index in (self.hover_row, row):
                if index is None or index >= len(self.row_art):
                    continue
                _rect, surface, icons = self.row_art[index]
                self.canvas.itemconfigure(surface, fill=CONTROL if index == row else CELL_OUTSIDE)
                for item in icons:
                    if item:
                        self.canvas.itemconfigure(item, fill=TEXT if index == row else MUTED)
            self.hover_row = row

    def _leave(self, _event: tk.Event) -> None:
        if self.grid_drag is None:
            self._set_hover(None, None)

    def _motion(self, event: tk.Event) -> None:
        if not self.interactive:
            return
        edge = self._resize_edge(event.x, event.y)
        cursors = {
            "nw": "size_nw_se", "se": "size_nw_se", "ne": "size_ne_sw", "sw": "size_ne_sw",
            "n": "size_ns", "s": "size_ns", "w": "size_we", "e": "size_we",
        }
        day = self._day_at(event.x, event.y)
        row = next((i for i, (rect, *_items) in enumerate(self.row_art)
                    if self._inside(rect, event.x, event.y)), None)
        self._set_hover(day, row)
        if edge:
            cursor = cursors[edge]
        elif day is not None or self._action_at(event.x, event.y):
            cursor = "hand2"
        else:
            cursor = "fleur" if event.y < self._header_height() else ""
        self.canvas.configure(cursor=cursor)

    def _resize_edge(self, x: int, y: int) -> str:
        if x >= self.width - 20 and y >= self.height - 20:
            return "se"
        horizontal = "w" if x < 7 else "e" if x >= self.width - 7 else ""
        vertical = "n" if y < 7 else "s" if y >= self.height - 7 else ""
        return vertical + horizontal

    def _header_height(self) -> int:
        return self.px(61, 37)

    def _drag_motion(self, event: tk.Event) -> None:
        if self.grid_drag is not None:
            day = self._day_at(event.x, event.y, include_gaps=True)
            if day is not None and day != self.grid_drag[1]:
                self.grid_drag = (self.grid_drag[0], day)
                self._draw_selection()
            return
        if self.drag is None:
            return
        edge, start_x, start_y, start_bounds = self.drag
        x, y, width, height = start_bounds
        dx, dy = event.x_root - start_x, event.y_root - start_y
        if edge == "move":
            bounds = x + dx, y + dy, width, height
            work = self._work_area(bounds)
        else:
            work = self._work_area(start_bounds)
            if "w" in edge:
                x = min(max(work.left, x + dx), x + width - min(width, MIN_WIDTH))
                width -= x - start_bounds[0]
            elif "e" in edge:
                width += dx
            if "n" in edge:
                y = min(max(work.top, y + dy), y + height - min(height, MIN_HEIGHT))
                height -= y - start_bounds[1]
            elif "s" in edge:
                height += dy
            bounds = x, y, min(width, work.right - x), min(height, work.bottom - y)
        self._set_bounds(self._fit_bounds(bounds, work))

    def _end_drag(self, _event: tk.Event | None) -> None:
        if self.drag is None:
            return
        self.drag = None
        # Tk 在空闲时应用 geometry；先刷新最终位置，再持久化实际窗口坐标。
        self.window.update_idletasks()
        bounds = self._bounds()
        # Windows 可能已经应用窗口尺寸，而画布的 Configure 仍在事件队列中。
        # 用同一个最终尺寸更新画布布局与持久化记录。
        width, height = bounds[2:]
        if width > 1 and height > 1 and (width, height) != (self.width, self.height):
            self.width, self.height = width, height
            if self.resize_refresh is None:
                self.resize_refresh = self.window.after_idle(self._render_size)
        _save_bounds(bounds)

    def _change_month(self, offset: int) -> None:
        self.range_draft = None
        self.editing = None
        self.sidebar_offset = 0
        if offset == 0:
            self.selected_day = datetime.now(BEIJING).date()
            self.month = self.selected_day.replace(day=1)
            self.follow_today = True
        else:
            year, month = divmod(self.month.year * 12 + self.month.month - 1 + offset, 12)
            if not 1601 <= year <= 9998:
                return
            self.month = date(year, month + 1, 1)
            self.selected_day = self.month
            self.follow_today = False
        self.refresh()

    def _choose_month(self) -> None:
        value = simpledialog.askstring(
            "跳转月份", "输入年月，例如 2026-11",
            initialvalue=f"{self.month:%Y-%m}", parent=self.window,
        )
        if value is None:
            return
        try:
            year, month = map(int, value.split("-"))
            if not 1601 <= year <= 9998:
                raise ValueError
            self.month = date(year, month, 1)
        except ValueError:
            messagebox.showerror("年月无效", "请输入 1601 至 9998 年之间的有效年月。", parent=self.window)
            return
        self.follow_today = False
        self._select_day(self.month)

    def _clock_refresh(self) -> None:
        self.clock_check = None
        self.refresh()

    def px(self, size: int, minimum: int = 1) -> int:
        return max(minimum, round(size * self.scale))

    def _rounded(
        self, rect: tuple[int, int, int, int], radius: int, fill: str, outline: str = "",
        *, square_left: bool = False, square_right: bool = False, tags: str = "art",
    ) -> int:
        x1, y1, x2, y2 = rect
        radius = min(radius, (x2 - x1) // 2, (y2 - y1) // 2)
        left, right = (0 if square_left else radius), (0 if square_right else radius)
        return self.canvas.create_polygon(
            x1, y1 + left, x1, y1, x1 + left, y1,
            x2 - right, y1, x2, y1, x2, y1 + right,
            x2, y2 - right, x2, y2, x2 - right, y2,
            x1 + left, y2, x1, y2, x1, y2 - left,
            smooth=True, splinesteps=10, fill=fill, outline=outline, width=1, tags=tags,
        )

    def _text(
        self, x: int, y: int, text: str, color: str, font_name: str,
        *, max_width: int | None = None, anchor: str = "w", tags: str = "art",
    ) -> int:
        face = self.fonts[font_name]
        text = " ".join(text.split())
        if max_width is not None and face.measure(text) > max_width:
            if face.measure("…") > max_width:
                text = ""
            else:
                left, right = 0, len(text)
                while left < right:
                    middle = (left + right + 1) // 2
                    if face.measure(text[:middle] + "…") <= max_width:
                        left = middle
                    else:
                        right = middle - 1
                text = text[:left] + "…"
        return self.canvas.create_text(x, y, text=text, fill=color, font=face, anchor=anchor, tags=tags)

    def _button(
        self, rect: tuple[int, int, int, int], label: str, action: Callable[[], None],
        *, color: str = TEXT, fill: str | None = CONTROL, font_name: str = "small",
    ) -> None:
        x1, y1, x2, y2 = rect
        if fill:
            self._rounded(rect, self.px(8), fill, PANEL_BORDER)
        self._text((x1 + x2) // 2, (y1 + y2) // 2, label, color, font_name, anchor="center")
        self.hits.append((rect, action))

    def _entry_prompt(self, name: str, show: bool) -> None:
        value = self.vars[name]
        prompt = self.entry_prompts[name]
        if show and not value.get():
            self.placeholders.add(name)
            value.set(prompt)
        elif not show and name in self.placeholders:
            if value.get() == prompt:
                value.set("")
            self.placeholders.discard(name)
        self.entries[name].configure(foreground=MUTED if name in self.placeholders else TEXT)

    def _set_entry(self, name: str, value: str) -> None:
        self.placeholders.discard(name)
        self.vars[name].set(value)
        self.entries[name].configure(foreground=TEXT)

    def _entry_value(self, name: str) -> str:
        value = self.vars[name].get()
        return "" if name in self.placeholders and value == self.entry_prompts[name] else value.strip()

    def _show_entry(self, name: str, rect: tuple[int, int, int, int], *, fill: str = CONTROL) -> None:
        x, y, right, bottom = rect
        item = self.entry_items[name]
        self.visible_entries.add(name)
        self.entries[name].configure(
            background=fill, disabledbackground=fill, state="disabled" if self.busy else "normal",
        )
        self.canvas.coords(item, x, y)
        self.canvas.itemconfigure(item, state="normal", width=max(1, right - x), height=max(1, bottom - y))
        self.canvas.tag_raise(item)

    def _submit_entry(self, name: str) -> str:
        if name == "range":
            self._submit_add()
        else:
            self._submit_edit()
        return "break"

    def _select_day(self, day: date) -> None:
        if day != self.selected_day:
            self.editing = None
            self.sidebar_offset = 0
            self.feedback = ""
        self.selected_day = day
        self.follow_today = False
        self.refresh()

    def _begin_add(self, start: date, end: date) -> None:
        if self.busy:
            return
        self.range_draft = (start, end)
        self.editing = None
        self.feedback = ""
        self._set_entry("range", "")
        self.refresh()
        self.entries["range"].focus_set()

    def _begin_edit(self, task: CalendarTask) -> None:
        if self.busy:
            return
        self.range_draft = None
        self.editing = task
        self.edit_color = task.color
        self.feedback = ""
        data = self.get_data()
        visible = self._sidebar_rows(read_tasks(data.get("tasks", [])), self._courses(data), datetime.now(BEIJING).date())
        index = next((i for i, row in enumerate(visible) if isinstance(row, CalendarTask) and row.key == task.key), None)
        if index is not None:
            self.sidebar_offset = index
        self._set_entry("title", task.title)
        self._set_entry("detail", str(task.data.get("detail") or ""))
        self.refresh()
        self._entry_prompt("detail", True)
        self.entries["title"].focus_set()
        self.entries["title"].selection_range(0, "end")

    def _choose_color(self, color: str) -> None:
        if not self.busy:
            self.edit_color = color
            self.refresh()

    def _submit_add(self) -> None:
        title = self._entry_value("range")
        dates = self.range_draft
        if not title or dates is None:
            return
        start, end = dates
        payload = {
            "title": title, "detail": "", "color": PALETTE[3][1],
            "start_day": start.isoformat(), "end_day": end.isoformat(),
        }

        def clear() -> None:
            self._set_entry("range", "")
            if self.range_draft == dates:
                self.range_draft = None
                self.canvas.focus_set()

        self._send_task_action("create", payload, clear)

    @staticmethod
    def _task_identity(task: CalendarTask) -> dict[str, Any]:
        return {"id": task.key, "version": task.data.get("version")}

    def _submit_edit(self) -> None:
        task = self.editing
        title = self._entry_value("title")
        if task is None or not title:
            return
        payload = {
            **self._task_identity(task), "title": title, "detail": self._entry_value("detail"), "color": self.edit_color,
            # 旧任务的起点只在绘制时从截止日推导，编辑标题或颜色不应将其变为跨天任务。
            "start_day": task.data.get("start_day"),
            "end_day": task.end.isoformat() if task.end else None,
        }

        def close() -> None:
            if self.editing is task:
                self.editing = None
                self.canvas.focus_set()

        self._send_task_action("edit", payload, close)

    def _change_task_status(self, task: CalendarTask, status: str) -> None:
        if self.busy:
            return
        if status == "cancelled" and not messagebox.askyesno(
            "取消任务", f"取消“{task.title}”？", parent=self.window,
        ):
            return

        def close() -> None:
            if status == "cancelled" and self.editing and self.editing.key == task.key:
                self.editing = None

        if self.on_task_action is not None:
            self.pending_status = task.key, status
        self._send_task_action(status, self._task_identity(task), close)

    def _send_task_action(
        self, op: str, payload: dict[str, Any], on_success: Callable[[], None],
    ) -> None:
        if self.busy:
            return
        if self.on_task_action is None:
            self.feedback = "当前窗口无法保存任务"
            self.refresh()
            return
        self.busy = True
        self.feedback = ""
        focused = self.window.focus_get()
        self.refresh()

        def completed(error: str | None) -> None:
            self.busy = False
            self.pending_status = None
            self.feedback = error or ""
            if not error:
                on_success()
            self.refresh()
            if error and isinstance(focused, tk.Entry) and focused.winfo_ismapped():
                focused.focus_set()

        self.on_task_action(op, payload, completed)

    def _panel(self, rect: tuple[int, int, int, int], radius: int) -> None:
        x1, y1, x2, y2 = rect
        self._rounded((x1, y1 + 2, x2 + 1, y2 + 2), radius, "#111b2a")
        self._rounded(rect, radius, PANEL, PANEL_BORDER)

    def refresh(self) -> None:
        now = datetime.now(BEIJING)
        if self.follow_today:
            self.selected_day = now.date()
            self.month = self.selected_day.replace(day=1)
        next_change = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        data = self.get_data()
        courses = self._courses(data)
        if self.selected_day == now.date():
            for course in courses:
                finish = course_finish(self.selected_day, course)
                if not course.get("cancelled") and now < finish < next_change:
                    next_change = finish
        task_data = data.get("tasks", [])
        if self.pending_status is not None:
            key, status = self.pending_status
            task_data = [
                {**task, "status": status} if task.get("id") == key else task
                for task in task_data
            ]
        tasks = read_tasks(task_data)
        active = [task for task in tasks if not task.done]
        overdue = sum(task.due is not None and task.due < now for task in active)
        undated = sum(task.start is None for task in active)
        for task in active:
            if task.due is not None and now <= task.due < next_change:
                next_change = task.due

        reports: dict[date, str] = {}
        for report in data.get("reports", []):
            slot = report.get("slot", "")
            if isinstance(slot, str):
                try:
                    day = date.fromisoformat(slot[:10])
                except ValueError:
                    continue
                if day not in reports or slot.endswith("-daily"):
                    reports[day] = slot

        self.canvas.delete("art", "selection")
        self.hits.clear()
        self.cells.clear()
        self.cell_art.clear()
        self.task_hits.clear()
        self.row_art.clear()
        self.hover_row = None
        self.range_box = None
        self.visible_entries: set[str] = set()
        self.scale = min(self.width / DEFAULT_WIDTH, self.height / DEFAULT_HEIGHT)
        for name, size, minimum in (
            ("heading", 26, 15), ("date", 18, 11), ("label", 16, 11), ("small", 13, 10), ("symbol", 15, 11),
        ):
            self.fonts[name].configure(size=-self.px(size, minimum))

        margin = self.px(12, 8)
        gap = self.px(14, 8)
        upper = margin
        lower = self.height - self.px(76, 48)
        right = self.width - margin
        main_right = margin + round((right - margin - gap) * 0.72)
        side_left = main_right + gap
        monthly = (margin, upper, main_right, lower)
        sidebar = (side_left, upper, right, lower)
        radius = self.px(18, 10)
        self._panel(monthly, radius)
        self._panel(sidebar, radius)
        self._draw_monthly(monthly, now.date(), tasks, reports)
        self._draw_side(sidebar, tasks, data, courses, now)
        self._draw_dock(overdue, undated, data.get("store_available", False), lower)
        for name in self.entry_items.keys() - self.visible_entries:
            self.canvas.itemconfigure(self.entry_items[name], state="hidden")
        if self.interactive:
            self._draw_resize_grip()
        if self.clock_check is not None:
            self.root.after_cancel(self.clock_check)
        delay = ceil((next_change - datetime.now(BEIJING)).total_seconds() * 1000) + 1
        self.clock_check = self.root.after(max(1, delay), self._clock_refresh)

    def _draw_monthly(
        self, rect: tuple[int, int, int, int], today: date,
        tasks: list[CalendarTask], reports: dict[date, str],
    ) -> None:
        x, y, right, bottom = rect
        pad = self.px(17, 9)
        left, inner_right = x + pad, right - pad
        header_y = y + self.px(31, 20)
        title = f"{self.month.year}年 {self.month.month}月"
        weekday = f"星期{'一二三四五六日'[today.weekday()]}"
        title_width = self.fonts["heading"].measure(title)
        week_width = self.fonts["small"].measure(weekday)
        self._text(left, header_y, title, TEXT, "heading")
        self.hits.append(((left, y + 9, left + title_width, self._header_height()), self._choose_month))
        self._text(left + title_width + self.px(11), header_y + 1, weekday, SECONDARY, "small")
        nav_x = left + title_width + self.px(20) + week_width
        nav_h, nav_w = self.px(24, 18), self.px(25, 17)
        nav_top = header_y - nav_h // 2
        for label, offset, width in (("‹", -1, nav_w), ("›", 1, nav_w), ("今天", 0, nav_w + self.px(12, 8))):
            self._button((nav_x, nav_top, nav_x + width, nav_top + nav_h), label,
                         lambda value=offset: self._change_month(value), color=SECONDARY, fill=None)
            nav_x += width

        grid_top, grid_bottom = y + self.px(85, 55), bottom - pad
        self.grid_gap = self.px(6, 4)
        columns = [left + (inner_right - left + self.grid_gap) * col // 7 for col in range(8)]
        rows = [grid_top + (grid_bottom - grid_top + self.grid_gap) * row // 6 for row in range(7)]
        for col, day_name in enumerate("一二三四五六日"):
            self._text(columns[col] + self.px(8, 5), grid_top - self.px(13, 9),
                       f"周{day_name}", SECONDARY, "small")

        first = self.month - timedelta(days=self.month.weekday())
        for index in range(42):
            day = first + timedelta(days=index)
            row, col = divmod(index, 7)
            cell = columns[col], rows[row], columns[col + 1] - self.grid_gap, rows[row + 1] - self.grid_gap
            self.cells[day] = cell
            self._draw_cell(cell, day, today, reports.get(day))
        for row in range(6):
            self._draw_week(first + timedelta(days=row * 7), tasks, columns, rows[row], rows[row + 1] - self.grid_gap)
        self._draw_selection()
        self._draw_add(rect)

    def _draw_cell(self, rect: tuple[int, int, int, int], day: date, today: date, report: str | None) -> None:
        l, t, r, b = rect
        in_month = day.month == self.month.month
        selected, current = day == self.selected_day, day == today
        border = ACCENT if selected else "#518a9b" if current else "#3e4c60" if in_month else ""
        fill = CELL if in_month else CELL_OUTSIDE
        if selected or current:
            self._rounded((l - 1, t - 1, r + 1, b + 1), self.px(8), "", "#315d70")
        hovered = self.interactive and day == self.hover_day
        surface = self._rounded(rect, self.px(8, 4), CELL_HOVER if hovered else fill, border)
        badge_x = l + self.px(20, 13)
        badge_y = t + self.px(15, 10)
        if current:
            radius = self.px(13, 9)
            self.canvas.create_oval(badge_x - radius, badge_y - radius, badge_x + radius, badge_y + radius,
                                    fill=ACCENT, outline="", tags="art")
        self._text(badge_x, badge_y, f"{day.day:02d}", "#082b38" if current else TEXT if in_month else MUTED,
                   "date", anchor="center")
        if report:
            report_x = r - self.px(33, 25)
            self.canvas.create_oval(report_x - 3, badge_y - 3, report_x + 3, badge_y + 3,
                                    fill=GREEN, outline="", tags="art")
            self.hits.append(((report_x - 7, badge_y - 7, report_x + 7, badge_y + 7),
                              lambda: self.open_work("report", report)))
        plus_x = r - self.px(13, 9)
        plus = self._text(plus_x, badge_y, "+", TEXT, "label", anchor="center")
        self.canvas.itemconfigure(plus, state="normal" if hovered else "hidden")
        self.cell_art[day] = (surface, plus, fill, border)
        if self.interactive:
            self.hits.append(((plus_x - 8, badge_y - 8, plus_x + 8, badge_y + 8),
                              lambda: self._quick_from_cell(day)))

    def _quick_from_cell(self, day: date) -> None:
        self._select_day(day)
        self._begin_add(day, day)

    def _draw_week(self, first: date, tasks: list[CalendarTask], columns: list[int], y: int, bottom: int) -> None:
        bars = week_bars(tasks, first)
        if not bars:
            return
        top = y + self.px(30, 19)
        line = self.px(19, 11)
        spacing = self.px(3, 2)
        capacity = max(1, (bottom - top - 2 + spacing) // (line + spacing))
        overflow = any(bar.lane >= capacity for bar in bars)
        lane_limit = capacity - int(overflow)
        unread = [0] * 7
        for bar in bars:
            if bar.lane >= lane_limit:
                for column in range(bar.left, bar.right + 1):
                    unread[column] += 1
                continue
            corner_pad = self.px(4, 2)
            left = columns[bar.left] + (0 if bar.continues_left else corner_pad)
            right = columns[bar.right + 1] - self.grid_gap - (0 if bar.continues_right else corner_pad)
            bar_top = min(top + (line + spacing) * bar.lane, bottom - line - 2)
            rect = left, bar_top, right, bar_top + line
            color = self.edit_color if self.editing and self.editing.key == bar.task.key else bar.task.color
            if bar.task.done:
                color = blend(color, CELL, 0.45)
            self._rounded(rect, self.px(6, 3), color, square_left=bar.continues_left,
                          square_right=bar.continues_right)
            inset = self.px(7, 4)
            brightness = sum(int(color[i:i + 2], 16) * weight for i, weight in ((1, .299), (3, .587), (5, .114)))
            color = "#18252f" if brightness > 137 else TEXT
            label = self._text(left + inset, bar_top + line // 2, bar.task.title, color, "small",
                               max_width=right - left - 2 * inset)
            if bar.task.done:
                bbox = self.canvas.bbox(label)
                if bbox is not None:
                    self.canvas.create_line(bbox[0] + 1, bar_top + line // 2 + 1,
                                            bbox[2] - 1, bar_top + line // 2 + 1, fill=color, tags="art")
            self.task_hits.append((rect, bar.task))

        for column, count in enumerate(unread):
            if count:
                x = columns[column] + self.px(8, 4)
                label = f"+{count} 更多"
                if self.fonts["small"].measure(label) > columns[column + 1] - columns[column] - self.grid_gap - 7:
                    label = f"+{count}"
                self._text(x, bottom - line // 2 - 1, label, SECONDARY, "small")
                self.hits.append(((columns[column], bottom - line - 2, columns[column + 1], bottom),
                                  lambda day=first + timedelta(days=column): self._select_day(day)))

    def _draw_selection(self) -> None:
        self.canvas.delete("selection")
        selection = self.grid_drag or self.range_draft
        if selection is None:
            return
        start, end = sorted(selection)
        for index, (day, cell) in enumerate(self.cells.items()):
            if not start <= day <= end:
                continue
            left, top, right, bottom = cell
            prev = day > start and index % 7 != 0
            following = day < end and index % 7 != 6 and day + timedelta(days=1) in self.cells
            if following:
                continue
            first_in_row = max(start, day - timedelta(days=index % 7))
            if prev and first_in_row in self.cells:
                left = self.cells[first_in_row][0]
            self._rounded((left, top, right, bottom), self.px(8, 4), "", ACCENT, tags="selection")

    def _draw_add(self, panel: tuple[int, int, int, int]) -> None:
        if self.range_draft is None or not self.interactive:
            return
        left, top, right, bottom = panel
        start, end = self.range_draft
        cell = self.cells.get(start) or self.cells.get(self.selected_day)
        if cell is None:
            return
        x = min(cell[0] + 2, right - self.px(195, 148))
        w = min(right - x - 7, self.px(255, 160))
        h = self.px(31, 23)
        y = min(bottom - h - 4, max(top + 3, cell[3] - h - 3))
        draw = (max(left + 4, x), y, x + w, y + h)
        self.range_box = draw
        self._rounded(draw, self.px(10), CELL_RANGE, ACCENT)
        submit = self.px(30, 21)
        self._show_entry("range", (draw[0] + 8, y + 2, draw[2] - submit, y + h - 2), fill=CELL_RANGE)
        self._button((draw[2] - submit, y, draw[2], y + h), "↵", self._submit_add, fill=None)


    def _draw_side(self, rect: tuple[int, int, int, int], tasks: list[CalendarTask],
                   data: dict[str, Any], courses: list[dict[str, Any]], now: datetime) -> None:
        x, y, right, bottom = rect
        pad = self.px(16, 8)
        left, inner_right = x + pad, right - pad
        title_y = y + self.px(31, 20)
        title = f"{self.selected_day.month}月{self.selected_day.day}日"
        action_w = self.px(27, 17)
        schedule = data.get("schedule") or {}
        badge = ""
        if schedule.get("semester_start_monday"):
            week = teaching_week(schedule, self.selected_day)
            badge = f"第 {week} 周" if week is not None else "非教学周"
        title_width = self.fonts["label"].measure(title)
        available = inner_right - left - action_w - 2
        badge_width = self.fonts["small"].measure(badge) + self.px(18, 12)
        badge_below = bool(badge and title_width + badge_width + self.px(6) > available)
        self._text(left, title_y, title, TEXT, "label", max_width=available)
        if badge:
            badge_x = left if badge_below else left + title_width + self.px(6)
            badge_y = title_y + self.px(21, 16) if badge_below else title_y
            half = self.px(10, 8)
            self._rounded((badge_x, badge_y - half, badge_x + badge_width, badge_y + half),
                          half, CELL_RANGE, ACCENT)
            self._text(badge_x + badge_width // 2, badge_y, badge, ACCENT, "small", anchor="center")
        self._button((inner_right - action_w, title_y - 11, inner_right, title_y + 11),
                     "···", self._sidebar_menu, color=SECONDARY, fill=None)

        status_h = self.px(44, 32)
        button_h = self.px(34, 27)
        status_top = bottom - pad - status_h
        button_top = status_top - self.px(13, 7) - button_h
        viewport_top = y + self.px(58, 42) + (self.px(19, 15) if badge_below else 0)
        viewport_bottom = button_top - self.px(10, 6)
        self.sidebar_list = (left, viewport_top, inner_right, viewport_bottom)
        self._draw_rows(self._sidebar_rows(tasks, courses, now.astimezone(BEIJING).date()), now)
        self._button(
            (left, button_top, inner_right, button_top + button_h),
            "保存中…" if self.busy else "+ 新建任务",
            lambda: self._begin_add(self.selected_day, self.selected_day), font_name="label",
        )

        state = self.feedback or self.startup_error or data.get("status") or "正在读取月历"
        indicator = "#e68c82" if self.feedback else GREEN if data.get("store_available") else "#e8aa65"
        self._rounded((left, status_top, inner_right, status_top + status_h),
                      self.px(10, 6), "#29384a", PANEL_BORDER)
        mid = status_top + status_h // 2
        lamp = inner_right - self.px(12, 8)
        if data.get("store_available") and not self.feedback:
            self.canvas.create_oval(lamp - 7, mid - 7, lamp + 7, mid + 7,
                                    fill="#315c5a", outline="", tags="art")
        self.canvas.create_oval(lamp - 4, mid - 4, lamp + 4, mid + 4, fill=indicator, outline="", tags="art")
        line_x = left + self.px(9, 6)
        if self.feedback:
            if self.fonts["small"].measure(state) > lamp - line_x - 8:
                self.hits.append(((left, status_top, inner_right, status_top + status_h),
                                  lambda: messagebox.showinfo("任务保存", state, parent=self.window)))
            self._text(line_x, mid, state, TEXT, "small", max_width=lamp - line_x - 8)
        else:
            self._text(line_x, mid, state, SECONDARY, "small", max_width=lamp - line_x - 8)

    def _courses(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        return courses_for_day(data.get("schedule") or {}, self.selected_day)

    def _sidebar_rows(self, tasks: list[CalendarTask],
                      courses: list[dict[str, Any]], today: date) -> list[SidebarRow]:
        day_label = "今日" if self.selected_day == today else "当日"
        dated = [task for task in tasks if task.covers(self.selected_day)]
        undated = [task for task in tasks if task.start is None and not task.done]
        rows: list[SidebarRow] = []
        for title, group in ((f"{day_label}课程", courses), (f"{day_label}任务", dated), ("未定日期", undated)):
            if group:
                rows.append(title)
                rows.extend(group)
        return rows

    @staticmethod
    def _visible_rows(heights: list[int], gap: int, capacity: int, offset: int) -> int:
        used = 0
        for index in range(offset, len(heights)):
            used += (gap if index > offset else 0) + heights[index]
            if used > capacity:
                return index
        return len(heights)

    @staticmethod
    def _last_row_offset(heights: list[int], gap: int, capacity: int) -> int:
        used = 0
        for index in range(len(heights) - 1, -1, -1):
            used += heights[index] + (gap if used else 0)
            if used > capacity:
                return min(index + 1, len(heights) - 1)
        return 0

    def _draw_rows(self, rows: list[SidebarRow], now: datetime) -> None:
        left, top, right, bottom = self.sidebar_list
        line = self.px(33, 25)
        course_line = self.px(44, 34)
        heading_line = self.px(23, 18)
        section_gap = self.px(9, 6)
        gap = self.px(3, 2)
        editor = self.px(108, 86)
        heights = []
        for index, row in enumerate(rows):
            if isinstance(row, str):
                heights.append(heading_line + (section_gap if index else 0))
            elif isinstance(row, dict):
                heights.append(course_line)
            else:
                editing = self.editing is not None and row.key == self.editing.key
                heights.append(line + (editor if editing else 0))
        capacity = max(0, bottom - top)
        self.sidebar_max = self._last_row_offset(heights, gap, capacity)
        self.sidebar_offset = min(self.sidebar_max, self.sidebar_offset)
        if not rows:
            self._text(left + 3, top + line // 2, "当日暂无课程或任务", MUTED, "small", max_width=right - left - 6)
            return
        if self.sidebar_max and capacity:
            right -= self.px(8, 6)
            track_x = right + self.px(6, 4)
            total = sum(heights) + gap * (len(heights) - 1)
            thumb = min(capacity, max(13, capacity * capacity // total))
            scrolled = sum(heights[:self.sidebar_offset]) + gap * self.sidebar_offset
            max_scrolled = sum(heights[:self.sidebar_max]) + gap * self.sidebar_max
            thumb_y = top + (capacity - thumb) * scrolled // max_scrolled
            self.canvas.create_line(track_x, top, track_x, bottom, fill="#3a495e", tags="art")
            self.canvas.create_line(track_x, thumb_y, track_x, thumb_y + thumb, width=3,
                                    fill="#7d93a9", capstyle="round", tags="art")
        y = top
        end = self._visible_rows(heights, gap, capacity, self.sidebar_offset)
        for index in range(self.sidebar_offset, end):
            row = rows[index]
            height = heights[index]
            if isinstance(row, str):
                self._text(left + 3, y + height - heading_line // 2, row, SECONDARY, "small")
            elif isinstance(row, dict):
                self._draw_course((left, y, right, y + height), row, now)
            else:
                self._draw_row((left, y, right, y + line), row, height > line)
                if height > line:
                    self._draw_editor((left, y + line, right, y + height))
            y += height + gap

    def _draw_course(self, rect: tuple[int, int, int, int], course: dict[str, Any], now: datetime) -> None:
        x, y, right, bottom = rect
        dim = course.get("cancelled") or course_is_finished(self.selected_day, course, now)
        surface = self._rounded(rect, self.px(7, 4), CELL_OUTSIDE)
        strip = x + self.px(5, 4)
        self.canvas.create_line(strip, y + 5, strip, bottom - 5, fill=MUTED if dim else ACCENT,
                                width=self.px(2), tags="art")
        left = x + self.px(13, 10)
        height = bottom - y
        width = right - left - self.px(6, 4)
        time_room = f"{course['start_time']}-{course['end_time']} {course.get('room', '')}".strip()
        name = f"{course['name']}（停课）" if course.get("cancelled") else course["name"]
        self._text(left, y + height // 4, time_room, MUTED if dim else SECONDARY, "small", max_width=width)
        self._text(left, bottom - height // 4, name, MUTED if dim else TEXT, "small", max_width=width)
        self.row_art.append((rect, surface, ()))
        if self.interactive:
            day = self.selected_day
            self.hits.append((rect, lambda: self.open_work("schedule_course", (day, course))))

    def _draw_row(self, rect: tuple[int, int, int, int], task: CalendarTask, editing: bool) -> None:
        x, y, right, bottom = rect
        cy = (y + bottom) // 2
        surface = self._rounded(rect, self.px(7, 4), CELL_OUTSIDE, ACCENT if editing else "")
        size = self.px(16, 12)
        pad = self.px(8, 5)
        check = (x + pad, cy - size // 2, x + pad + size, cy - size // 2 + size)
        self._rounded(check, self.px(4, 3), "#277990" if task.done else PANEL, "#7a90a5")
        if task.done:
            l, t, r, b = check
            self.canvas.create_line(l+3, cy, l+size//2-1, b-4, r-3, t+3,
                                    fill=TEXT, width=self.px(2), tags="art")
        pencil, trash = right - self.px(43, 32), right - self.px(15, 11)
        label_left = check[2] + self.px(8, 5)
        label = self._text(label_left, cy, task.title, MUTED if task.done else TEXT, "small",
                           max_width=pencil - label_left - self.px(9, 6))
        if task.done:
            bounds = self.canvas.bbox(label)
            if bounds is not None:
                self.canvas.create_line(bounds[0]+1, cy+1, bounds[2]-1, cy+1, fill=MUTED, tags="art")
        edit_icon = self._text(pencil, cy, "\ue70f", MUTED, "symbol", anchor="center")
        trash_icon = self._text(trash, cy, "\ue74d", MUTED, "symbol", anchor="center")
        self.row_art.append((rect, surface, (edit_icon, trash_icon)))
        if self.interactive:
            hit = self.px(10, 8)
            self.hits.extend((
                ((x, y, check[2] + 4, bottom), lambda: self._change_task_status(task, "pending" if task.done else "done")),
                ((pencil - hit, y, pencil + hit, bottom), lambda: self._begin_edit(task)),
                ((trash - hit, y, min(right, trash + hit), bottom), lambda: self._change_task_status(task, "cancelled")),
            ))

    def _draw_editor(self, rect: tuple[int, int, int, int]) -> None:
        if not self.interactive:
            return
        x, y, right, bottom = rect
        self._rounded(rect, self.px(8), CELL_OUTSIDE, PANEL_BORDER)
        pad = self.px(7, 4)
        left, inner_right = x + pad, right - pad
        h = self.px(27, 21)
        for index, name in enumerate(("title", "detail")):
            top = y + pad + index * (h + pad)
            self._rounded((left, top, inner_right, top + h), self.px(6), CONTROL, ACCENT if index == 0 else PANEL_BORDER)
            self._show_entry(name, (left + 5, top + 2, inner_right - 5, top + h - 2))
        footer_h = self.px(24, 20)
        top = bottom - pad - footer_h
        save_w = self.px(44, 32)
        self._button((left, top, left + save_w, top + footer_h), "保存", self._submit_edit)
        palette_left = left + save_w + pad
        pitch = (inner_right - palette_left) / len(PALETTE)
        radius = min(self.px(8, 5), max(3, int(pitch / 2) - 2))
        cy = top + footer_h // 2
        for index, (_name, color) in enumerate(PALETTE):
            cx = palette_left + round((index + 0.5) * pitch)
            if color == self.edit_color:
                self.canvas.create_oval(cx-radius-3, cy-radius-3, cx+radius+3, cy+radius+3,
                                        outline=ACCENT, tags="art")
            self.canvas.create_oval(cx-radius, cy-radius, cx+radius, cy+radius,
                                    fill=color, outline="", tags="art")
            half = max(radius + 1, int(pitch / 2))
            self.hits.append(((cx - half, top, cx + half, top + footer_h), lambda c=color: self._choose_color(c)))

    def _wheel(self, event: tk.Event) -> None:
        x, y = event.x_root - self.canvas.winfo_rootx(), event.y_root - self.canvas.winfo_rooty()
        if not self.interactive or not self.sidebar_max or not self._inside(self.sidebar_list, x, y):
            return
        step = max(1, abs(event.delta) // 120)
        self.sidebar_offset = max(0, min(self.sidebar_max, self.sidebar_offset + (step if event.delta < 0 else -step)))
        self.refresh()

    def _sidebar_menu(self) -> None:
        if self.sidebar_menu is not None:
            self.sidebar_menu.destroy()
        menu = self.sidebar_menu = tk.Menu(self.window, tearoff=False, background=PANEL, foreground=TEXT,
                                          activebackground=CONTROL, activeforeground=TEXT)
        menu.add_command(label="今天", command=lambda: self._change_month(0))
        menu.add_command(label="跳转月份", command=self._choose_month)
        menu.add_command(label="在工作台查看当日任务",
                         command=lambda: self.open_work("tasks", self.selected_day.isoformat()))
        menu.add_separator()
        menu.add_command(label="导入课表…", command=lambda: self.open_work("schedule_import", None))
        menu.add_command(label="管理课表…", command=lambda: self.open_work("schedule", None))
        menu.add_command(label=DESKTOP_MODE_ACTION, command=lambda: self.set_interactive(False))
        try:
            menu.tk_popup(self.window.winfo_pointerx(), self.window.winfo_pointery())
        finally:
            menu.grab_release()

    def _draw_dock(self, overdue: int, undated: int, available: bool, panel_bottom: int) -> None:
        buttons = (
            (f"逾期 {overdue}", "overdue"),
            (f"未定日期 {undated}", "undated"),
            ("日报归档", "reports"),
            ("运行监控", "items"),
            ("工作台", "tasks"),
        )
        spacing = self.px(23, 12)
        widths = [self.fonts["label"].measure(label) + spacing for label, _route in buttons]
        h = self.px(44, 28)
        y = panel_bottom + (self.height - panel_bottom - h) // 2
        pad = self.px(10, 6)
        dot_w = self.px(26, 20)
        width = sum(widths) + pad + dot_w
        x = (self.width - width) // 2
        self._panel((x, y, x + width, y + h), self.px(22, 13))
        x += pad
        for (label, route), width in zip(buttons, widths):
            txt = "#f3a596" if route == "overdue" and overdue else TEXT
            self._button((x, y + 4, x + width, y + h - 4), label,
                         lambda section=route: self.open_work(section, None), color=txt, fill=None, font_name="label")
            x += width
        cx, cy = x + dot_w // 2 - 2, y + h // 2
        self.canvas.create_oval(cx-7, cy-7, cx+7, cy+7, fill="#315951" if available else "#60513e", outline="", tags="art")
        self.canvas.create_oval(cx-4, cy-4, cx+4, cy+4, fill=GREEN if available else "#e8aa65", outline="", tags="art")

    def _draw_resize_grip(self) -> None:
        # 透明色键区域不会接收鼠标；边缘上的短标记保留实际可按住的缩放区。
        for x, y, dx, dy in (
            (4, 4, 1, 1), (self.width - 5, 4, -1, 1),
            (4, self.height - 5, 1, -1), (self.width - 5, self.height - 5, -1, -1),
        ):
            for size in (5, 9, 13):
                self.canvas.create_line(x + size * dx, y, x, y + size * dy,
                                        fill="#60768b", width=2, tags="art")
        for x, y, dx, dy in (
            (self.width // 2, 4, 1, 0), (self.width // 2, self.height - 5, 1, 0),
            (4, self.height // 2, 0, 1), (self.width - 5, self.height // 2, 0, 1),
        ):
            self.canvas.create_line(x - 9 * dx, y - 9 * dy, x + 9 * dx, y + 9 * dy,
                                    fill="#60768b", width=2, capstyle="round", tags="art")
