"""登录恢复后的短时窗口收尾；只最小化，不关闭客户端或抢夺焦点。"""
from collections.abc import Iterator
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import PureWindowsPath
import time


class Windows:
    def __init__(self) -> None:
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user.EnumWindows.argtypes = [self.callback_type, wintypes.LPARAM]
        self.user.EnumWindows.restype = wintypes.BOOL
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.GetWindowThreadProcessId.restype = wintypes.DWORD
        for name in ('IsWindowVisible', 'IsIconic'):
            function = getattr(self.user, name)
            function.argtypes = [wintypes.HWND]
            function.restype = wintypes.BOOL
        self.user.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user.ShowWindowAsync.restype = wintypes.BOOL
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                         wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL

    def snapshot(self, process: str) -> dict[tuple[int, int], bool]:
        """以窗口句柄与进程ID标识窗口，值表示是否正在展开显示。"""
        result = {}

        def visit(hwnd: int, unused: int) -> bool:
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            handle = self.kernel.OpenProcess(0x1000, False, pid.value)
            if not handle:
                return True
            try:
                size = wintypes.DWORD(32768)
                path = ctypes.create_unicode_buffer(size.value)
                if self.kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                    if PureWindowsPath(path.value).name.lower() == process.lower():
                        result[(hwnd, pid.value)] = bool(self.user.IsWindowVisible(hwnd)
                                                       and not self.user.IsIconic(hwnd))
            finally:
                self.kernel.CloseHandle(handle)
            return True

        if not self.user.EnumWindows(self.callback_type(visit), 0):
            raise OSError('无法枚举窗口')
        return result

    def minimize(self, key: tuple[int, int]) -> None:
        hwnd, expected_pid = key
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == expected_pid:
            # SW_SHOWMINNOACTIVE：最小化且不激活其他窗口，不发送关闭消息。
            if not self.user.ShowWindowAsync(hwnd, 7):
                raise OSError('无法提交窗口最小化请求')


@contextmanager
def minimize_after_recovery(process: str, state: dict) -> Iterator[None]:
    """只包围有副作用的恢复动作；结束后观察5秒，原有展开窗口始终保留。"""
    backend = None
    protected = set()
    if os.name == 'nt':
        try:
            backend = Windows()
            protected = {key for key, shown in backend.snapshot(process).items() if shown}
        except Exception as exc:
            backend = None  # 没有可靠的恢复前快照时，宁可不动窗口。
            state['window_cleanup_error'] = type(exc).__name__
    try:
        yield
    finally:
        if backend is not None:
            try:
                handled = set()
                # 操作完成后再收尾，避免最小化干扰微信的登录状态探针。
                for attempt in range(11):
                    for key, shown in backend.snapshot(process).items():
                        if shown and key not in protected and key not in handled:
                            backend.minimize(key)
                            handled.add(key)
                    if attempt < 10:
                        time.sleep(0.5)
                state['windows_minimized'] = len(handled)
                state.pop('window_cleanup_error', None)
            except Exception as exc:
                # 收尾失败不能覆盖原始登录异常或伪造登录成功。
                state['window_cleanup_error'] = type(exc).__name__
