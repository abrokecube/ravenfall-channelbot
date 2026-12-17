"""The windows of other processes: finding a process's main window, and asking it to close."""

import ctypes
from ctypes import wintypes

GW_OWNER = 4
WM_CLOSE = 0x0010

# Its own instance, so the argument types below aren't set for everyone using ctypes.windll
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_EnumWindowsProc, wintypes.LPARAM]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetWindow.restype = wintypes.HWND
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


def main_window(pid: int) -> int | None:
    """The handle of a process's topmost visible window that no other window owns.

    None if it has none, like a game run with -batchmode. Only windows on this
    process's own desktop are found, sandboxed ones included.
    """
    found: list[int] = []

    def check(hwnd, _):
        owner_pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value == pid and _user32.IsWindowVisible(hwnd) and not _user32.GetWindow(hwnd, GW_OWNER):
            found.append(hwnd)
            return False  # stops the listing
        return True

    _user32.EnumWindows(_EnumWindowsProc(check), 0)
    return found[0] if found else None


def ask_to_close(hwnd: int) -> bool:
    """Asks a window to close, as its close button does, without waiting. False if it couldn't be asked."""
    return bool(_user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
