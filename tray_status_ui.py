"""Windows System Tray Status & Settings UI for Agent Bridge (Checklist Item 6).

Architecture & Safety Guarantees:
- Reuses existing reviewed backend modules (`user_config.py`, `orca_projects.py`,
  `text_orders.py`) and existing configuration/state/credential files (`user-config.json`,
  `projects-config.json`, `delivery-config.json`, `orders.sqlite3`, `bearer.dpapi`).
- Strictly NO second scheduler (`HAS_JOB_SCHEDULER = False`): never polls Orca worker inboxes
  to settle jobs, never launches workers, never runs Mammouth browser delivery, and never holds
  `server-lease.sqlite3`, `worker-lease.sqlite3`, `continuation-lease.sqlite3`, or
  `profile-lease.sqlite3`.
- Opens `orders.sqlite3` strictly read-only (`?mode=ro` / `?mode=ro&immutable=1`) and never
  exposes plaintext `bearer.dpapi` tokens or `origin_proof` values.
- Minimizes to the Windows notification area (`Shell_NotifyIconW`) on window minimize or close
  while background MCP/Orca jobs continue independently in `server.py`; exiting the Tray UI
  also leaves the backend server and running jobs completely untouched.
- Focus-safe: starts withdrawn before widget construction, never steals foreground focus on
  background refreshes or job completions, and supports `--start-minimized` and `--no-activate`
  (`WS_EX_NOACTIVATE` / `SW_SHOWNOACTIVATE`) so fullscreen/windowed user apps and games are
  never interrupted.
"""

from __future__ import annotations

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext, suppress
import ctypes
import ctypes.wintypes as wt
from datetime import UTC, datetime
import hashlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import platform
import queue
import socket
import sqlite3
import stat
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.request

_RUNTIME_ROOT = Path(__file__).resolve().parent
HAS_JOB_SCHEDULER: bool = False


def _is_reparse_entry(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(stat.S_ISLNK(info.st_mode) or reparse)


_SIBLING_MODULE_NAMES = frozenset({
    "server",
    "result_receipt",
    "user_config",
    "orca_projects",
    "text_orders",
    "text_continuation",
    "quota_status",
    "automatic_delivery",
    "browser_delivery",
    "completion_outbox",
    "tray_status_ui",
})


class _TraySiblingFinder(importlib.abc.MetaPathFinder):
    """Pin all Agent Bridge sibling imports strictly to `_RUNTIME_ROOT` (works under `python -B -P`)."""

    def __init__(self, root: Path):
        self.root = root

    def find_spec(self, fullname: str, path=None, target=None):
        if fullname not in _SIBLING_MODULE_NAMES:
            return None
        candidate = self.root / f"{fullname}.py"
        if not candidate.is_file() or _is_reparse_entry(candidate):
            raise ModuleNotFoundError(
                f"No module named '{fullname}' in runtime directory '{self.root}'",
                name=fullname,
            )
        return importlib.util.spec_from_file_location(fullname, candidate)


def _install_tray_import_isolation(root: Path) -> None:
    if __name__ == "__main__":
        raw_pythonpath = os.environ.pop("PYTHONPATH", "")
        leaked_dirs = {
            os.path.normcase(str(Path(entry).resolve()))
            for entry in raw_pythonpath.split(os.pathsep)
            if entry.strip()
        }
        root_norm = os.path.normcase(str(root))
        cleaned_sys_path: list[str] = [str(root)]
        for entry in sys.path:
            if not entry:
                continue
            try:
                norm = os.path.normcase(str(Path(entry).resolve()))
            except OSError:
                continue
            if norm == root_norm or norm in leaked_dirs:
                continue
            cleaned_sys_path.append(entry)
        sys.path[:] = cleaned_sys_path
        sys.modules["tray_status_ui"] = sys.modules[__name__]

    sys.meta_path[:] = [
        finder for finder in sys.meta_path if not isinstance(finder, _TraySiblingFinder)
    ]
    sys.meta_path.insert(0, _TraySiblingFinder(root))


_install_tray_import_isolation(_RUNTIME_ROOT)


def _load_local_sibling(module_name: str):
    existing = sys.modules.get(module_name)
    existing_file = getattr(existing, "__file__", None) if existing is not None else None
    if existing is not None and existing_file and Path(existing_file).resolve().parent == _RUNTIME_ROOT:
        return existing
    candidate = _RUNTIME_ROOT / f"{module_name}.py"
    if not candidate.is_file() or _is_reparse_entry(candidate):
        raise ModuleNotFoundError(
            f"No module named '{module_name}' in runtime directory '{_RUNTIME_ROOT}'",
            name=module_name,
        )
    spec = importlib.util.spec_from_file_location(module_name, candidate)
    if spec is None or spec.loader is None:
        raise ModuleNotFoundError(f"Could not load '{module_name}' from '{candidate}'", name=module_name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return mod


_user_config = _load_local_sibling("user_config")
_orca_projects = _load_local_sibling("orca_projects")
_text_orders = _load_local_sibling("text_orders")


# ---------------------------------------------------------------------------
# Win32 Desktop & Notification Area (`Shell_NotifyIconW`) Primitives (64-bit Safe)
# ---------------------------------------------------------------------------

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_NULL = 0x0000
WM_COMMAND = 0x0111
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_TRAY_IPC = WM_APP + 2

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9

GWLP_WNDPROC = -4
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_NOACTIVATE = 0x08000000

WM_MOUSEACTIVATE = 0x0021
WH_CBT = 5
HCBT_ACTIVATE = 5
HCBT_SETFOCUS = 9
WM_WINDOWPOSCHANGING = 0x0046
MA_NOACTIVATE = 3
HWND_BOTTOM = 1
GW_HWNDNEXT = 2

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

PM_REMOVE = 0x0001

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_GRAYED = 0x00000001
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

IDI_APPLICATION = 32512
IDI_WARNING = 32515
IDI_INFORMATION = 32516

TRAY_CMD_RESTORE = 1001
TRAY_CMD_MINIMIZE = 1002
TRAY_CMD_REFRESH = 1003
TRAY_CMD_TOGGLE_DELIVERY = 1004
TRAY_CMD_EXIT = 1005
TRAY_IPC_RESTORE_NOACTIVATE = 2001

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", wt.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wt.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wt.HICON),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class _ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wt.BOOL),
        ("xHotspot", wt.DWORD),
        ("yHotspot", wt.DWORD),
        ("hbmMask", wt.HBITMAP),
        ("hbmColor", wt.HBITMAP),
    ]


class _WINDOWPOS(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("hwndInsertAfter", wt.HWND),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("cx", ctypes.c_int),
        ("cy", ctypes.c_int),
        ("flags", wt.UINT),
    ]


def _win32_apis():
    if os.name != "nt":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wt.HMODULE
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wt.DWORD

    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t
    user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
    user32.GetWindow.restype = wt.HWND
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wt.ATOM
    user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
    user32.UnregisterClassW.restype = wt.BOOL
    user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
    ]
    user32.CreateWindowExW.restype = wt.HWND
    user32.DestroyWindow.argtypes = [wt.HWND]
    user32.DestroyWindow.restype = wt.BOOL
    user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    user32.FindWindowW.restype = wt.HWND
    user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wt.UINT
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    user32.PeekMessageW.restype = wt.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.TranslateMessage.restype = wt.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetActiveWindow.argtypes = []
    user32.GetActiveWindow.restype = wt.HWND
    user32.SetActiveWindow.argtypes = [wt.HWND]
    user32.SetActiveWindow.restype = wt.HWND
    user32.GetFocus.argtypes = []
    user32.GetFocus.restype = wt.HWND
    user32.IsChild.argtypes = [wt.HWND, wt.HWND]
    user32.IsChild.restype = wt.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.GetParent.argtypes = [wt.HWND]
    user32.GetParent.restype = wt.HWND
    user32.SetWindowPos.argtypes = [
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT
    ]
    user32.SetWindowPos.restype = wt.BOOL
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
    user32.SetWindowsHookExW.restype = wt.HANDLE
    user32.CallNextHookEx.argtypes = [wt.HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.UnhookWindowsHookEx.argtypes = [wt.HANDLE]
    user32.UnhookWindowsHookEx.restype = wt.BOOL
    kernel32.VirtualProtect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    kernel32.VirtualProtect.restype = wt.BOOL

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
        user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    else:
        user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long

    user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = wt.HICON
    user32.CreateIconIndirect.argtypes = [ctypes.POINTER(_ICONINFO)]
    user32.CreateIconIndirect.restype = wt.HICON
    user32.DestroyIcon.argtypes = [wt.HICON]
    user32.DestroyIcon.restype = wt.BOOL

    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wt.HMENU
    user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
    user32.AppendMenuW.restype = wt.BOOL
    user32.SetMenuDefaultItem.argtypes = [wt.HMENU, wt.UINT, wt.UINT]
    user32.SetMenuDefaultItem.restype = wt.BOOL
    user32.TrackPopupMenu.argtypes = [
        wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.LPVOID
    ]
    user32.TrackPopupMenu.restype = wt.BOOL
    user32.DestroyMenu.argtypes = [wt.HMENU]
    user32.DestroyMenu.restype = wt.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    user32.GetCursorPos.restype = wt.BOOL

    user32.GetProcessWindowStation.argtypes = []
    user32.GetProcessWindowStation.restype = wt.HANDLE
    user32.GetThreadDesktop.argtypes = [wt.DWORD]
    user32.GetThreadDesktop.restype = wt.HANDLE
    user32.GetUserObjectInformationW.argtypes = [
        wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD)
    ]
    user32.GetUserObjectInformationW.restype = wt.BOOL

    gdi32.CreateDIBSection.argtypes = [
        wt.HDC, ctypes.POINTER(_BITMAPINFOHEADER), wt.UINT,
        ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wt.HBITMAP
    gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, wt.LPCVOID]
    gdi32.CreateBitmap.restype = wt.HBITMAP
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteObject.restype = wt.BOOL

    shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wt.BOOL

    return {
        "user32": user32,
        "shell32": shell32,
        "gdi32": gdi32,
        "kernel32": kernel32,
    }


_WIN32 = _win32_apis()


def get_foreground_hwnd() -> int:
    if _WIN32 is None:
        return 0
    return int(_WIN32["user32"].GetForegroundWindow() or 0)


def get_window_process_id(hwnd: int) -> int:
    """Owning process id of `hwnd` (0 when unknown / no window)."""
    if _WIN32 is None or not hwnd:
        return 0
    pid = wt.DWORD(0)
    _WIN32["user32"].GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def is_bridge_owned_hwnd(hwnd: int) -> bool:
    """True when `hwnd` belongs to this Tray UI process (any Tk toplevel, tray window, or helper window)."""
    return bool(hwnd) and get_window_process_id(hwnd) == os.getpid()


def get_thread_active_hwnd() -> int:
    """Calling thread's (queue-local) active window; non-zero even when this process is in the background."""
    if _WIN32 is None:
        return 0
    return int(_WIN32["user32"].GetActiveWindow() or 0)


def get_thread_focus_hwnd() -> int:
    """Calling thread's (queue-local) keyboard focus window."""
    if _WIN32 is None:
        return 0
    return int(_WIN32["user32"].GetFocus() or 0)


def is_window_visible_hwnd(hwnd: int) -> bool:
    if _WIN32 is None or not hwnd:
        return False
    return bool(_WIN32["user32"].IsWindowVisible(hwnd))


def is_window_iconic_hwnd(hwnd: int) -> bool:
    if _WIN32 is None or not hwnd:
        return False
    return bool(_WIN32["user32"].IsIconic(hwnd))


_TK_DLL_CANDIDATES = ("tcl9tk90.dll", "tcl9tk91.dll", "tk90.dll", "tk86t.dll", "tk86.dll")
_TK_ACTIVATION_IMPORTS = ("SetActiveWindow", "SetForegroundWindow")
_TK_SLOT_CACHE: dict[str, int] | None = None


def _tk_user32_import_slots() -> dict[str, int]:
    """Addresses of Tk's own `user32` import-table slots for its activation calls (cached; {} if unavailable).

    Only Tk's IAT entries are located; nothing is written here. Supports PE32+ and PE32 images.
    """
    global _TK_SLOT_CACHE
    if _TK_SLOT_CACHE is not None:
        return _TK_SLOT_CACHE
    slots: dict[str, int] = {}
    if _WIN32 is not None:
        k = _WIN32["kernel32"]
        for dll_name in _TK_DLL_CANDIDATES:
            base = int(k.GetModuleHandleW(dll_name) or 0)
            if not base:
                continue
            try:
                u32 = lambda off: ctypes.c_uint32.from_address(base + off).value  # noqa: E731
                u16 = lambda off: ctypes.c_uint16.from_address(base + off).value  # noqa: E731
                pe = u32(0x3C)
                if u32(pe) != 0x00004550:  # "PE\0\0"
                    continue
                opt = pe + 24
                magic = u16(opt)
                if magic == 0x20B:
                    import_rva, thunk_size, ordinal_flag = u32(opt + 120), 8, 1 << 63
                    read_thunk = lambda addr: ctypes.c_uint64.from_address(addr).value  # noqa: E731
                elif magic == 0x10B:
                    import_rva, thunk_size, ordinal_flag = u32(opt + 104), 4, 1 << 31
                    read_thunk = lambda addr: ctypes.c_uint32.from_address(addr).value  # noqa: E731
                else:
                    continue
                desc = base + import_rva
                while import_rva:
                    name_rva = ctypes.c_uint32.from_address(desc + 12).value
                    if not name_rva:
                        break
                    if ctypes.string_at(base + name_rva).decode("ascii", "replace").lower() == "user32.dll":
                        # Names come from the import lookup table (OriginalFirstThunk); without it, skip safely.
                        lookup_rva = ctypes.c_uint32.from_address(desc).value
                        iat_rva = ctypes.c_uint32.from_address(desc + 16).value
                        i = 0
                        while lookup_rva and iat_rva:
                            thunk = read_thunk(base + lookup_rva + i * thunk_size)
                            if not thunk:
                                break
                            if not thunk & ordinal_flag:
                                fname = ctypes.string_at(base + int(thunk) + 2).decode("ascii", "replace")
                                if fname in _TK_ACTIVATION_IMPORTS:
                                    slots[fname] = base + iat_rva + i * thunk_size
                            i += 1
                    desc += 20
            except Exception:
                slots = {}
            if slots:
                break
    _TK_SLOT_CACHE = slots
    return slots


def _write_pointer_slot(slot: int, value: int) -> bool:
    k = _WIN32["kernel32"]
    size = ctypes.sizeof(ctypes.c_void_p)
    old = wt.DWORD()
    if not k.VirtualProtect(slot, size, 0x04, ctypes.byref(old)):  # PAGE_READWRITE
        return False
    try:
        ctypes.c_size_t.from_address(slot).value = value
    finally:
        k.VirtualProtect(slot, size, old.value, ctypes.byref(old))
    return True


def _read_pointer_slot(slot: int) -> int:
    return int(ctypes.c_size_t.from_address(slot).value)


class _TkActivationImportGate:
    """Install-once pass-through gates on Tk's own `user32` imports `SetActiveWindow` / `SetForegroundWindow`.

    Tk's `UpdateWrapper` calls `SetActiveWindow(wrapper)` once per thread (`tsdPtr->firstWindow`) when the first
    toplevel wrapper is created, even for a withdrawn `--start-minimized` root; Tk 9.0 does so for every
    supported pre-map lifecycle (`withdraw`, `wm state iconic`, `iconify`, `-disabled`; see
    windows-rollout-20261206/tray-fallback-focus-review-20261206/lifecycle-experiment). If the process still
    holds a foreground-activation right, that call can be granted the foreground (observed on the interactive
    Default desktop: `LDPlayerMainFrame -> TkTopLevel`), and a `WH_CBT` veto may only run after the foreground
    queue switched, so the reliable prevention is not issuing it.

    Lifecycle: each slot is written at most once per process and never restored, and every thunk (plus the
    original-function wrapper it calls) is owned by this gate for the life of the process. There is therefore
    no restore step whose failure could leave Tk calling a released callback. Outside `blocking()` the thunks
    are pure pass-through; a failed slot write simply leaves that import unintercepted (the `WH_CBT` veto still
    applies).
    """

    _NAMES = _TK_ACTIVATION_IMPORTS

    def __init__(
        self,
        *,
        slots_fn: Callable[[], Mapping[str, int]] = lambda: _tk_user32_import_slots(),
        read_slot: Callable[[int], int] = _read_pointer_slot,
        write_slot: Callable[[int, int], bool] = _write_pointer_slot,
        make_thunk: Callable[[str, int, Callable[..., Any]], tuple[Any, Any, int]] | None = None,
    ) -> None:
        self._slots_fn = slots_fn
        self._read_slot = read_slot
        self._write_slot = write_slot
        self._make_thunk = make_thunk or self._make_ctypes_thunk
        self._installed: dict[str, bool] | None = None
        self._owned: list[Any] = []  # thunks + original wrappers; never released
        self._blockers: list[tuple[Callable[[int], bool], Callable[[str, int], None] | None]] = []

    @staticmethod
    def _make_ctypes_thunk(fname: str, orig_ptr: int, dispatch: Callable[..., Any]) -> tuple[Any, Any, int]:
        restype = wt.HWND if fname == "SetActiveWindow" else wt.BOOL
        proto = ctypes.WINFUNCTYPE(restype, wt.HWND)
        orig = proto(orig_ptr)
        thunk = proto(lambda hwnd: dispatch(fname, hwnd, orig))
        return orig, thunk, int(ctypes.cast(thunk, ctypes.c_void_p).value or 0)

    def ensure_installed(self) -> dict[str, bool]:
        if self._installed is not None:
            return self._installed
        installed: dict[str, bool] = {}
        for fname, slot in dict(self._slots_fn() or {}).items():
            if fname not in self._NAMES:
                continue
            orig_ptr = int(self._read_slot(slot) or 0)
            if not orig_ptr:
                installed[fname] = False
                continue
            orig, thunk, thunk_ptr = self._make_thunk(fname, orig_ptr, self._dispatch)
            # Own both before the write so a written slot can never reference a released callback.
            self._owned.extend([orig, thunk])
            installed[fname] = bool(thunk_ptr) and bool(self._write_slot(slot, thunk_ptr))
        self._installed = installed
        return installed

    def _dispatch(self, fname: str, hwnd: Any, orig: Callable[[Any], Any]) -> Any:
        target = int(hwnd or 0)
        if target and self._blockers:
            should_block, on_block = self._blockers[-1]
            blocked = False
            with suppress(Exception):
                blocked = bool(should_block(target))
            if blocked:
                if on_block is not None:
                    with suppress(Exception):
                        on_block(fname, target)
                if fname == "SetActiveWindow":
                    return _WIN32["user32"].GetActiveWindow() if _WIN32 is not None else None
                return False
        return orig(hwnd)

    @contextmanager
    def blocking(
        self,
        should_block: Callable[[int], bool],
        on_block: Callable[[str, int], None] | None = None,
    ):
        installed = self.ensure_installed()
        entry = (should_block, on_block)
        self._blockers.append(entry)
        try:
            yield any(installed.values())
        finally:
            # Only the blocker stack changes on exit; slots and thunks stay in place (pass-through).
            with suppress(ValueError):
                self._blockers.remove(entry)


_TK_ACTIVATION_GATE = _TkActivationImportGate()


def intercept_tk_activation_calls(
    should_block: Callable[[int], bool],
    on_block: Callable[[str, int], None] | None = None,
):
    """Within this context, drop Tk's own `SetActiveWindow` / `SetForegroundWindow` calls on blocked windows.

    See `_TkActivationImportGate` for why and for the install-once, never-released thunk lifecycle.
    """
    if _WIN32 is None:
        return nullcontext(False)
    return _TK_ACTIVATION_GATE.blocking(should_block, on_block)


@contextmanager
def veto_thread_activation(
    *,
    allow_hwnds: Sequence[int] | Callable[[], Sequence[int]] = (),
    on_veto: Callable[[int, int], None] | None = None,
):
    """Thread-local `WH_CBT` guard that vetoes activation and keyboard-focus changes on this thread's windows.

    Tk itself activates its toplevel wrapper outside Python's control: the first wrapper creation
    (`UpdateWrapper`, inside `update_idletasks()`) calls `SetFocus(child)` + `SetActiveWindow(wrapper)` even
    while the root is withdrawn. When the process still holds a foreground-activation right (e.g. it was just
    started by the foreground process), that activation hands the *foreground* to the hidden status window
    and takes keyboard focus away from the user's app or game before any click. Within this context every
    `HCBT_ACTIVATE` / `HCBT_SETFOCUS` for a window of the current thread is refused (except `allow_hwnds`,
    e.g. the hidden tray activation sink (may be a callable evaluated per event), and focus removal), so no
    activation request is made at all.
    The hook is installed for the calling thread only and removed on exit; user clicks outside guarded
    non-activating transitions are unaffected, so click-to-activate and keyboard input keep working.
    """
    if _WIN32 is None:
        yield None
        return
    u = _WIN32["user32"]
    holder: dict[str, Any] = {"hook": None}

    def _allowed() -> set[int]:
        hwnds = allow_hwnds() if callable(allow_hwnds) else allow_hwnds
        return {int(h) for h in hwnds if h}

    @HOOKPROC
    def _cbt_proc(code, wparam, lparam):
        if code in (HCBT_ACTIVATE, HCBT_SETFOCUS):
            target = int(wparam or 0)
            if target and target not in _allowed():
                if on_veto is not None:
                    with suppress(Exception):
                        on_veto(int(code), target)
                return 1
        return u.CallNextHookEx(holder["hook"], code, wparam, lparam)

    hook = u.SetWindowsHookExW(WH_CBT, _cbt_proc, None, _WIN32["kernel32"].GetCurrentThreadId())
    holder["hook"] = hook
    try:
        yield hook
    finally:
        if hook:
            u.UnhookWindowsHookEx(hook)
        holder["hook"] = None


def inspect_win32_desktop_environment() -> dict[str, Any]:
    """Return empirical Windows platform, window station, desktop, and shell tray presence."""
    tk_ver: str | None = None
    with suppress(Exception):
        import tkinter

        tk_ver = str(tkinter.TkVersion)

    if _WIN32 is None:
        return {
            "os_name": os.name,
            "platform": platform.platform(),
            "python_version": sys.version.split()[0],
            "tk_version": tk_ver,
            "window_station": None,
            "desktop_name": None,
            "interactive_default_desktop": False,
            "shell_tray_present": False,
        }

    u = _WIN32["user32"]
    k = _WIN32["kernel32"]

    def _obj_name(handle) -> str | None:
        if not handle:
            return None
        buf = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD(0)
        if u.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
        return None

    winsta = _obj_name(u.GetProcessWindowStation())
    desk = _obj_name(u.GetThreadDesktop(k.GetCurrentThreadId()))
    tray_hwnd = u.FindWindowW("Shell_TrayWnd", None)
    return {
        "os_name": os.name,
        "platform": platform.platform(),
        "python_version": sys.version.split()[0],
        "tk_version": tk_ver,
        "window_station": winsta,
        "desktop_name": desk,
        "interactive_default_desktop": bool(
            winsta and desk and winsta.lower() == "winsta0" and desk.lower() == "default"
        ),
        "shell_tray_present": bool(tray_hwnd),
    }


def _create_badge_hicon(rgb: tuple[int, int, int]) -> tuple[int, bool]:
    """Create a crisp 16x16 32-bit ARGB badge HICON (`(hicon, owns_handle)`)."""
    if _WIN32 is None:
        return 0, False
    u = _WIN32["user32"]
    g = _WIN32["gdi32"]
    size = 16
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = size
    bmi.biHeight = -size  # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0  # BI_RGB
    bits = ctypes.c_void_p()
    hbm_color = g.CreateDIBSection(None, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if not hbm_color or not bits.value:
        fallback = u.LoadIconW(None, ctypes.c_void_p(IDI_INFORMATION))
        return int(fallback or 0), False

    r, gr, b = rgb
    px = (ctypes.c_uint32 * (size * size)).from_address(bits.value)
    center = (size - 1) / 2.0
    for y in range(size):
        for x in range(size):
            dist_sq = (x - center) ** 2 + (y - center) ** 2
            idx = y * size + x
            if dist_sq <= 46.0:
                if dist_sq >= 34.0:
                    # Subtle dark border ring
                    br, bg, bb = max(0, r - 45), max(0, gr - 45), max(0, b - 45)
                    px[idx] = (0xFF << 24) | (br << 16) | (bg << 8) | bb
                elif 5 <= x <= 10 and 7 <= y <= 8:
                    # Crisp white bridge bar in center
                    px[idx] = 0xFFFFFFFF
                else:
                    px[idx] = (0xFF << 24) | (r << 16) | (gr << 8) | b
            else:
                px[idx] = 0x00000000

    mask_bytes = (ctypes.c_ubyte * (size * 2))()
    hbm_mask = g.CreateBitmap(size, size, 1, 1, mask_bytes)
    if not hbm_mask:
        g.DeleteObject(hbm_color)
        fallback = u.LoadIconW(None, ctypes.c_void_p(IDI_INFORMATION))
        return int(fallback or 0), False

    ii = _ICONINFO()
    ii.fIcon = True
    ii.xHotspot = 0
    ii.yHotspot = 0
    ii.hbmMask = hbm_mask
    ii.hbmColor = hbm_color
    hicon = u.CreateIconIndirect(ctypes.byref(ii))
    g.DeleteObject(hbm_color)
    g.DeleteObject(hbm_mask)
    if not hicon:
        fallback = u.LoadIconW(None, ctypes.c_void_p(IDI_INFORMATION))
        return int(fallback or 0), False
    return int(hicon), True


def _get_window_long_ptr(hwnd: int, index: int) -> int:
    u = _WIN32["user32"]
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        return int(u.GetWindowLongPtrW(hwnd, index))
    return int(u.GetWindowLongW(hwnd, index))


def _set_window_long_ptr(hwnd: int, index: int, value: int) -> int:
    u = _WIN32["user32"]
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        return int(u.SetWindowLongPtrW(hwnd, index, value))
    return int(u.SetWindowLongW(hwnd, index, value))


def _get_exstyle(hwnd: int) -> int:
    return _get_window_long_ptr(hwnd, GWL_EXSTYLE)


def _set_exstyle(hwnd: int, style: int) -> None:
    _set_window_long_ptr(hwnd, GWL_EXSTYLE, style)


def _resolve_toplevel_hwnd(tk_root) -> int:
    """Resolve the Win32 outer top-level HWND for a Tk root window."""
    if _WIN32 is None:
        return 0
    u = _WIN32["user32"]
    wid = int(tk_root.winfo_id())
    parent = int(u.GetParent(wid) or 0)
    return parent if parent else wid


class Win32TrayController:
    """Native Win32 notification area (`Shell_NotifyIconW`) & IPC controller with zero focus stealing."""

    BADGE_PALETTE: dict[str, tuple[int, int, int]] = {
        "ready": (16, 185, 129),      # Emerald
        "active": (59, 130, 246),     # Blue
        "attention": (245, 158, 11),  # Amber
        "offline": (100, 116, 139),   # Slate
    }

    def __init__(
        self,
        *,
        instance_tag: str,
        on_action: Callable[[str], None],
        get_menu_state: Callable[[], dict[str, Any]] | None = None,
        shell_notify_fn: Callable[[int, Any], bool] | None = None,
    ):
        self.instance_tag = instance_tag
        self.on_action = on_action
        self.get_menu_state = get_menu_state
        self._shell_notify_fn = shell_notify_fn
        self.class_name = f"AgentBridgeTrayNotify_{instance_tag}"
        self.window_title = f"AgentBridgeTrayWindow_{instance_tag}"
        self.hwnd: int = 0
        self._hinst = 0
        self._atom = 0
        self._wnd_proc_ref = None
        self._icons: dict[str, tuple[int, bool]] = {}
        self._current_badge: str = "offline"
        self._tooltip: str = "Agent Bridge Tray Status"
        self.shell_tray_present: bool = False
        self.shell_notify_registered: bool = False
        self.last_shell_notify_error: int = 0
        self.notify_call_history: list[dict[str, Any]] = []
        self._msg_taskbar_created: int = 0

    @staticmethod
    def window_title_for_state_dir(state_dir: Path) -> tuple[str, str]:
        norm = os.path.normcase(str(state_dir.resolve(strict=False)))
        tag = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
        return tag, f"AgentBridgeTrayWindow_{tag}"

    @classmethod
    def notify_existing_instance(cls, state_dir: Path, *, activate: bool = True) -> bool:
        """If an instance is already running for `state_dir`, ask it to restore its window and return True."""
        if _WIN32 is None:
            return False
        u = _WIN32["user32"]
        tag, title = cls.window_title_for_state_dir(state_dir)
        cls_name = f"AgentBridgeTrayNotify_{tag}"
        existing = int(u.FindWindowW(cls_name, title) or 0)
        if not existing:
            return False
        cmd = TRAY_CMD_RESTORE if activate else TRAY_IPC_RESTORE_NOACTIVATE
        return bool(u.PostMessageW(existing, WM_TRAY_IPC, cmd, 0))

    def start(self, *, tooltip: str = "Agent Bridge Tray Status", badge: str = "offline") -> None:
        if _WIN32 is None or self.hwnd:
            return
        u = _WIN32["user32"]
        k = _WIN32["kernel32"]
        self._tooltip = tooltip[:127]
        self._current_badge = badge if badge in self.BADGE_PALETTE else "offline"
        self._hinst = k.GetModuleHandleW(None)
        self._msg_taskbar_created = int(u.RegisterWindowMessageW("TaskbarCreated") or 0)

        for key, rgb in self.BADGE_PALETTE.items():
            self._icons[key] = _create_badge_hicon(rgb)

        @WNDPROC
        def _proc(hwnd, msg, wparam, lparam):
            return self._handle_wnd_message(hwnd, msg, wparam, lparam)

        self._wnd_proc_ref = _proc
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wnd_proc_ref
        wc.hInstance = self._hinst
        wc.lpszClassName = self.class_name
        self._atom = int(u.RegisterClassExW(ctypes.byref(wc)) or 0)

        # Hidden 0x0 top-level window (never shown): receives both WM_TRAYICON and TaskbarCreated, and serves as
        # the thread-local activation sink while the status window is shown/minimized without activation.
        hwnd = u.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            self.class_name,
            self.window_title,
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            self._hinst,
            None,
        )
        self.hwnd = int(hwnd or 0)
        self._try_register_or_modify(initial=True)

    def _invoke_shell_notify(self, dw_message: int, nid: NOTIFYICONDATAW) -> bool:
        if self._shell_notify_fn is not None:
            ok = bool(self._shell_notify_fn(dw_message, nid))
            err = 0 if ok else -1
        else:
            ctypes.set_last_error(0)
            ok = bool(_WIN32["shell32"].Shell_NotifyIconW(dw_message, ctypes.byref(nid)))
            err = 0 if ok else ctypes.get_last_error()
        self.last_shell_notify_error = err
        self.notify_call_history.append({
            "message": dw_message,
            "ok": ok,
            "cb_size": int(nid.cbSize),
            "tip": nid.szTip,
            "badge": self._current_badge,
            "error": err,
        })
        if len(self.notify_call_history) > 50:
            self.notify_call_history = self.notify_call_history[-50:]
        return ok

    def _build_nid(self) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        hicon, _ = self._icons.get(self._current_badge, (0, False))
        nid.hIcon = hicon
        nid.szTip = self._tooltip[:127]
        return nid

    def _try_register_or_modify(self, *, initial: bool = False) -> bool:
        if _WIN32 is None or not self.hwnd:
            return False
        self.shell_tray_present = bool(_WIN32["user32"].FindWindowW("Shell_TrayWnd", None))
        nid = self._build_nid()
        if initial or not self.shell_notify_registered:
            self.shell_notify_registered = self._invoke_shell_notify(NIM_ADD, nid)
            return self.shell_notify_registered
        ok = self._invoke_shell_notify(NIM_MODIFY, nid)
        if not ok:
            self.shell_notify_registered = self._invoke_shell_notify(NIM_ADD, nid)
            return self.shell_notify_registered
        return True

    def update(self, *, tooltip: str, badge: str) -> bool:
        new_tip = tooltip[:127]
        new_badge = badge if badge in self.BADGE_PALETTE else "offline"
        changed = (new_tip != self._tooltip) or (new_badge != self._current_badge) or (not self.shell_notify_registered)
        self._tooltip = new_tip
        self._current_badge = new_badge
        if changed and self.hwnd:
            return self._try_register_or_modify(initial=False)
        return bool(self.shell_notify_registered)

    def ensure_registered(
        self,
        *,
        tooltip: str | None = None,
        badge: str | None = None,
    ) -> bool:
        """Verify or retry `Shell_NotifyIconW` registration and return truthful registration status."""
        if tooltip is not None:
            self._tooltip = tooltip[:127]
        if badge is not None and badge in self.BADGE_PALETTE:
            self._current_badge = badge
        if _WIN32 is None or not self.hwnd:
            self.shell_notify_registered = False
            return False
        return self._try_register_or_modify(initial=not self.shell_notify_registered)

    def pump_events(self) -> None:
        if _WIN32 is None or not self.hwnd:
            return
        u = _WIN32["user32"]
        msg = wt.MSG()
        while u.PeekMessageW(ctypes.byref(msg), self.hwnd, 0, 0, PM_REMOVE):
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))

    def _build_context_menu_items(self, state: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Build ordered context-menu entries (localized labels from `state['menu_labels']`, English fallback)."""
        minimized = bool(state.get("minimized", False))
        deliv_on = bool(state.get("delivery_enabled", False))
        deliv_locked = bool(state.get("delivery_env_locked", False))
        labels = state.get("menu_labels") if isinstance(state.get("menu_labels"), Mapping) else {}
        lbl_open = str(labels.get("open") or _user_config.ui_label("tray.menu_open", language="en"))
        lbl_min = str(labels.get("minimize") or _user_config.ui_label("tray.menu_minimize", language="en"))
        lbl_refresh = str(labels.get("refresh") or _user_config.ui_label("tray.menu_refresh", language="en"))
        if deliv_locked:
            deliv_label = str(
                labels.get("delivery_pinned") or _user_config.ui_label("tray.menu_delivery_pinned", language="en")
            )
        elif deliv_on:
            deliv_label = str(
                labels.get("delivery_disable") or _user_config.ui_label("tray.menu_delivery_disable", language="en")
            )
        else:
            deliv_label = str(
                labels.get("delivery_enable") or _user_config.ui_label("tray.menu_delivery_enable", language="en")
            )
        lbl_exit = str(labels.get("exit") or _user_config.ui_label("tray.menu_exit", language="en"))

        items: list[dict[str, Any]] = [
            {"kind": "item", "cmd": TRAY_CMD_RESTORE, "flags": MF_STRING, "label": lbl_open, "default": True},
        ]
        if not minimized:
            items.append({"kind": "item", "cmd": TRAY_CMD_MINIMIZE, "flags": MF_STRING, "label": lbl_min})
        items.append({"kind": "item", "cmd": TRAY_CMD_REFRESH, "flags": MF_STRING, "label": lbl_refresh})
        items.append({"kind": "separator"})
        items.append({
            "kind": "item",
            "cmd": TRAY_CMD_TOGGLE_DELIVERY,
            "flags": MF_STRING | (MF_GRAYED if deliv_locked else 0),
            "label": deliv_label,
        })
        items.append({"kind": "separator"})
        items.append({"kind": "item", "cmd": TRAY_CMD_EXIT, "flags": MF_STRING, "label": lbl_exit})
        return items

    def _show_context_menu(self) -> None:
        if _WIN32 is None or not self.hwnd:
            return
        u = _WIN32["user32"]
        hmenu = u.CreatePopupMenu()
        if not hmenu:
            return
        try:
            state = self.get_menu_state() if self.get_menu_state is not None else {}
            for item in self._build_context_menu_items(state):
                if item["kind"] == "separator":
                    u.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
                else:
                    u.AppendMenuW(hmenu, int(item["flags"]), int(item["cmd"]), str(item["label"]))
                    if item.get("default"):
                        u.SetMenuDefaultItem(hmenu, int(item["cmd"]), 0)

            pt = wt.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            # Standard Win32 tray menu dismissal requirement (only on human right-click):
            u.SetForegroundWindow(self.hwnd)
            cmd = int(
                u.TrackPopupMenu(
                    hmenu,
                    TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                    pt.x,
                    pt.y,
                    0,
                    self.hwnd,
                    None,
                )
            )
            u.PostMessageW(self.hwnd, WM_NULL, 0, 0)
            if cmd:
                self._dispatch_command_id(cmd)
        finally:
            u.DestroyMenu(hmenu)

    def _dispatch_command_id(self, cmd: int) -> None:
        mapping = {
            TRAY_CMD_RESTORE: "restore",
            TRAY_IPC_RESTORE_NOACTIVATE: "restore_noactivate",
            TRAY_CMD_MINIMIZE: "minimize",
            TRAY_CMD_REFRESH: "refresh",
            TRAY_CMD_TOGGLE_DELIVERY: "toggle_delivery",
            TRAY_CMD_EXIT: "exit",
        }
        action = mapping.get(cmd)
        if action:
            self.on_action(action)

    def _handle_wnd_message(self, hwnd, msg, wparam, lparam) -> int:
        u = _WIN32["user32"]
        if self._msg_taskbar_created and msg == self._msg_taskbar_created:
            self.shell_notify_registered = False
            if not self._try_register_or_modify(initial=True):
                self.on_action("tray_registration_lost")
            return 0
        if msg == WM_TRAYICON:
            event = int(lparam) & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self.on_action("restore")
                return 0
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_context_menu()
                return 0
            return 0
        if msg in (WM_TRAY_IPC, WM_COMMAND):
            cmd = int(wparam) & 0xFFFF
            self._dispatch_command_id(cmd)
            return 0
        return int(u.DefWindowProcW(hwnd, msg, wparam, lparam))

    def stop(self) -> None:
        if _WIN32 is None:
            return
        u = _WIN32["user32"]
        if self.hwnd and self.shell_notify_registered:
            nid = self._build_nid()
            with suppress(Exception):
                self._invoke_shell_notify(NIM_DELETE, nid)
            self.shell_notify_registered = False
        if self.hwnd:
            with suppress(Exception):
                u.DestroyWindow(self.hwnd)
            self.hwnd = 0
        for _, (hicon, owned) in list(self._icons.items()):
            if owned and hicon:
                with suppress(Exception):
                    u.DestroyIcon(hicon)
        self._icons.clear()
        if self._atom and self._hinst:
            with suppress(Exception):
                u.UnregisterClassW(self.class_name, self._hinst)
            self._atom = 0
        self._wnd_proc_ref = None


# ---------------------------------------------------------------------------
# Shared Backend Status & Settings Facade (`TrayStatusBackend` — No Scheduler)
# ---------------------------------------------------------------------------


def probe_lease_held_readonly(lease_path: Path) -> bool:
    """Return True iff `lease_path` already exists on disk and another process holds an active SQLite lock on it.

    Never creates `lease_path` or parent directories, and immediately rolls back its transient probe.
    """
    if _is_reparse_entry(lease_path) or not lease_path.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(lease_path, timeout=0, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return False
    except (sqlite3.OperationalError, PermissionError) as error:
        msg = str(error).lower()
        return (
            isinstance(error, PermissionError)
            or getattr(error, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            or "locked" in msg
            or "busy" in msg
        )
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn is not None:
            with suppress(sqlite3.Error, OSError):
                conn.close()


def probe_loopback_mcp_auth_gate(port: int, *, timeout_seconds: float = 0.25) -> dict[str, Any]:
    """Secret-free loopback probe: verify whether `127.0.0.1:<port>/mcp` is listening and enforcing HTTP 401 Bearer."""
    if not 1 <= int(port) <= 65535:
        return {"listening": False, "auth_gate_401": False, "status_code": None}
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_seconds)
        if sock.connect_ex(("127.0.0.1", int(port))) != 0:
            return {"listening": False, "auth_gate_401": False, "status_code": None}
    req = urllib.request.Request(f"http://127.0.0.1:{int(port)}/mcp", method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            code = int(resp.status)
            return {"listening": True, "auth_gate_401": code == 401, "status_code": code}
    except urllib.error.HTTPError as http_err:
        try:
            code = int(http_err.code)
            www_auth = (http_err.headers.get("WWW-Authenticate") or "") if http_err.headers else ""
            return {
                "listening": True,
                "auth_gate_401": code == 401 and "bearer" in www_auth.lower(),
                "status_code": code,
            }
        finally:
            with suppress(Exception):
                http_err.close()
    except Exception:
        return {"listening": True, "auth_gate_401": False, "status_code": None}


def _sqlite_readonly_uri(db_path: Path) -> str:
    has_wal = Path(f"{db_path}-wal").exists() or Path(f"{db_path}-shm").exists()
    query = "mode=ro" if has_wal else "mode=ro&immutable=1"
    return f"{db_path.resolve().as_uri()}?{query}"


class TrayStatusBackend:
    """Pure read-only status collector and shared-backend settings mutator for the Windows Tray UI.

    Never runs a worker or browser delivery scheduler (`HAS_JOB_SCHEDULER == False`).
    """

    has_scheduler: bool = False

    def __init__(
        self,
        *,
        user_config_path: Path | str | None = None,
        state_dir: Path | str | None = None,
        orca_exe: Path | str | None = None,
        program_root: Path | None = None,
        env: Mapping[str, str] | None = None,
        orca_cache_ttl_seconds: float = 12.0,
        orca_status_timeout_seconds: float = _user_config.TRAY_ORCA_STATUS_TIMEOUT_SECONDS,
        allow_startup_recovery: bool = False,
        registry_hints: Mapping[str, Any] | None = None,
        windows_languages: Sequence[str] | str | None = None,
        status_runner_fn: Callable[..., Any] | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        git_executable: str = "git",
    ):
        self.program_root = (program_root or _RUNTIME_ROOT).resolve()
        self.env: dict[str, str] = dict(env if env is not None else os.environ)
        self.git_executable: str = git_executable
        self.orca_cache_ttl_seconds = max(0.0, float(orca_cache_ttl_seconds))
        self.orca_status_timeout_seconds = max(0.1, float(orca_status_timeout_seconds))
        self._explicit_orca_exe = str(orca_exe).strip() if orca_exe and str(orca_exe).strip() else None
        self.allow_startup_recovery = bool(allow_startup_recovery)
        self.registry_hints = registry_hints
        self.windows_languages = windows_languages
        self._status_runner_fn = status_runner_fn
        self._monotonic_fn = monotonic_fn
        self._sleep_fn = sleep_fn
        self.startup_path_error: str | None = None

        cfg_arg = (
            str(user_config_path).strip()
            if user_config_path is not None and str(user_config_path).strip()
            else self.env.get("BRIDGE_USER_CONFIG", "").strip()
        )
        state_arg = (
            str(state_dir).strip()
            if state_dir is not None and str(state_dir).strip()
            else self.env.get("BRIDGE_STATE_DIR", "").strip()
        )

        self.user_config_path: Path | None = None
        self.explicit_state_dir: Path | None = None
        if cfg_arg:
            try:
                self.user_config_path = _user_config.validate_local_windows_path(
                    cfg_arg, role="user configuration path", env=self.env
                )
            except _user_config.UserConfigError as error:
                if not self.allow_startup_recovery:
                    raise
                self.startup_path_error = str(error)
        elif not state_arg:
            with suppress(_user_config.UserConfigError):
                default_cfg = _user_config.default_user_config_path(env=self.env)
                if default_cfg.is_file():
                    self.user_config_path = default_cfg
                elif self.allow_startup_recovery and not (
                    self.program_root / ".state" / "fixed-text" / "orders.sqlite3"
                ).is_file():
                    self.user_config_path = default_cfg

        if state_arg:
            try:
                self.explicit_state_dir = _user_config.validate_local_windows_path(
                    state_arg, role="state directory", forbid_system_dirs=True, env=self.env
                )
            except _user_config.UserConfigError as error:
                if not self.allow_startup_recovery:
                    raise
                self.startup_path_error = (
                    f"{self.startup_path_error}; {error}" if self.startup_path_error else str(error)
                )

        if self.startup_path_error and self.user_config_path is None and self.explicit_state_dir is None:
            with suppress(_user_config.UserConfigError):
                self.user_config_path = _user_config.default_user_config_path(env=self.env)

        self._orca_cache_lock = threading.Lock()
        self._orca_cache_epoch: int = 0
        self._cached_orca_snapshot: dict[str, Any] | None = None
        self._cached_orca_error: str | None = None
        self._cached_orca_runtime: dict[str, Any] | None = None
        self._cached_git_status: dict[str, Any] | None = None
        self._cached_orca_at: float = 0.0

    def _invalidate_orca_cache(self) -> int:
        with self._orca_cache_lock:
            self._orca_cache_epoch += 1
            self._cached_orca_at = 0.0
            return self._orca_cache_epoch

    def apply_probed_orca_runtime(
        self,
        runtime_diag: Mapping[str, Any] | None,
        *,
        refresh_projects_if_ready: bool = True,
    ) -> None:
        """Commit an already-probed Orca runtime status so follow-up UI snapshots avoid duplicate status subprocesses."""
        if not isinstance(runtime_diag, Mapping) or runtime_diag.get("status") == "not_probed":
            self._invalidate_orca_cache()
            return
        with self._orca_cache_lock:
            self._orca_cache_epoch += 1
            commit_epoch = self._orca_cache_epoch

        rt_copy = dict(runtime_diag)
        proj_snap: dict[str, Any] | None = None
        proj_err: str | None = None
        if rt_copy.get("reachable"):
            if refresh_projects_if_ready:
                try:
                    resolved = self.resolve_paths()
                    if resolved["orca_exe"] is not None and self._orca_cache_epoch == commit_epoch:
                        reg = self._build_project_registry(resolved)
                        proj_snap = reg.list_projects()
                except Exception as error:
                    proj_snap = None
                    proj_err = str(error)
            else:
                proj_snap = self._cached_orca_snapshot
                proj_err = self._cached_orca_error
        else:
            proj_snap = None
            proj_err = rt_copy.get("action")

        with self._orca_cache_lock:
            if self._orca_cache_epoch == commit_epoch:
                self._cached_orca_runtime = rt_copy
                self._cached_orca_snapshot = proj_snap
                self._cached_orca_error = proj_err
                self._cached_orca_at = float(self._monotonic_fn())

    def resolve_paths(self) -> dict[str, Any]:
        cfg = None
        cfg_error: str | None = self.startup_path_error
        if self.user_config_path is not None:
            try:
                cfg = _user_config.load_user_config_readonly(
                    self.user_config_path, must_exist=False, env=self.env
                )
            except _user_config.UserConfigError as error:
                cfg_error = f"{cfg_error}; {error}" if cfg_error else str(error)

        if self.explicit_state_dir is not None:
            state_root = self.explicit_state_dir
            external = True
        elif cfg is not None:
            state_root = cfg.resolved_state_dir
            external = True
        elif self.user_config_path is not None and not (
            self.program_root / ".state" / "fixed-text" / "orders.sqlite3"
        ).is_file():
            state_root = self.user_config_path.parent / "state"
            external = True
        else:
            state_root = self.program_root / ".state"
            external = False

        orders_dir = state_root / "fixed-text"
        browser_dir = state_root / "browser-delivery"
        orders_db = orders_dir / "orders.sqlite3"
        projects_cfg_env = self.env.get("BRIDGE_PROJECTS_CONFIG", "").strip()
        if projects_cfg_env:
            projects_cfg_path = Path(projects_cfg_env)
        elif cfg is not None:
            projects_cfg_path = cfg.resolved_projects_config
        else:
            projects_cfg_path = orders_dir / "projects-config.json"

        port = cfg.port if cfg is not None else _user_config.DEFAULT_USER_PORT
        connector_project = (
            self.env.get("ORCA_MCP_PROJECT")
            or (cfg.connector_project if cfg is not None else _user_config.DEFAULT_CONNECTOR_PROJECT)
        )

        explicit_orca = self._explicit_orca_exe or self.env.get("BRIDGE_ORCA_EXE", "").strip() or None
        orca_res = _user_config.resolve_effective_orca_executable(
            cfg,
            explicit_orca_exe=explicit_orca,
            env=self.env,
            runtime_root=self.program_root,
            registry_hints=self.registry_hints,
        )
        eff_orca = Path(orca_res["effective_path"]) if orca_res["effective_path"] else None

        ui_language = _user_config.resolve_ui_language(
            cfg.ui_language if cfg is not None else None,
            windows_languages=self.windows_languages,
        )

        return {
            "user_config": cfg,
            "user_config_error": cfg_error,
            "state_root": state_root,
            "external_state": external,
            "orders_dir": orders_dir,
            "browser_dir": browser_dir,
            "orders_db": orders_db,
            "projects_config_path": projects_cfg_path,
            "port": port,
            "connector_project": connector_project,
            "orca_exe": eff_orca,
            "orca_resolution": orca_res,
            "ui_language": ui_language,
        }

    def read_orders_readonly(self, orders_db: Path, *, limit: int = 100) -> dict[str, Any]:
        """Read orders, chosen workspaces, Mammouth delivery states, and conversation bindings read-only."""
        empty_counts = {
            "total": 0,
            "queued": 0,
            "running": 0,
            "completed": 0,
            "failed": 0,
            "unknown": 0,
            "ambiguous_hold": 0,
            "waiting_for_agent_login": 0,
        }
        if not orders_db.exists():
            return {
                "db_exists": False,
                "db_valid": True,
                "db_error": None,
                "counts": empty_counts,
                "orders": [],
                "conversation_defaults": [],
            }
        try:
            _text_orders.validate_orders_database_readonly(orders_db)
        except Exception as error:
            return {
                "db_exists": True,
                "db_valid": False,
                "db_error": str(error),
                "counts": empty_counts,
                "orders": [],
                "conversation_defaults": [],
            }
        if orders_db.stat().st_size == 0:
            return {
                "db_exists": True,
                "db_valid": True,
                "db_error": None,
                "counts": empty_counts,
                "orders": [],
                "conversation_defaults": [],
            }

        uri = _sqlite_readonly_uri(orders_db)
        counts = dict(empty_counts)
        orders_out: list[dict[str, Any]] = []
        conv_out: list[dict[str, Any]] = []

        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                tables = {
                    str(r["name"])
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                if "real_job" not in tables:
                    return {
                        "db_exists": True,
                        "db_valid": True,
                        "db_error": None,
                        "counts": counts,
                        "orders": [],
                        "conversation_defaults": [],
                    }

                job_cols = {str(r["name"]) for r in db.execute("PRAGMA table_info(real_job)").fetchall()}
                for st, cnt in db.execute("SELECT status, COUNT(*) FROM real_job GROUP BY status").fetchall():
                    key = str(st)
                    c = int(cnt)
                    counts["total"] += c
                    if key in counts:
                        counts[key] = c

                if "legacy_workspace_status" in job_cols:
                    held_row = db.execute(
                        "SELECT COUNT(*) FROM real_job WHERE status='queued' AND legacy_workspace_status='ambiguous_hold'"
                    ).fetchone()
                    counts["ambiguous_hold"] = int(held_row[0]) if held_row else 0

                has_binding = "chat_binding" in tables
                has_notices = "completion_notifications" in tables
                has_outcomes = "notification_outcomes" in tables
                has_cont = "continuation_attempts" in tables

                bindings_by_job: dict[str, dict[str, Any]] = {}
                if has_binding:
                    for brow in db.execute("SELECT job_id, chat_url, blocked FROM chat_binding").fetchall():
                        bindings_by_job[str(brow["job_id"])] = {
                            "chat_url": brow["chat_url"],
                            "blocked": bool(brow["blocked"]),
                        }

                notices_by_job: dict[str, dict[str, Any]] = {}
                if has_notices:
                    for nrow in db.execute(
                        "SELECT job_id, chat_url, state FROM completion_notifications"
                    ).fetchall():
                        notices_by_job[str(nrow["job_id"])] = {
                            "chat_url": nrow["chat_url"],
                            "state": nrow["state"],
                        }

                outcomes_by_job: dict[str, str] = {}
                if has_outcomes:
                    for orow in db.execute("SELECT job_id, outcome FROM notification_outcomes").fetchall():
                        outcomes_by_job[str(orow["job_id"])] = str(orow["outcome"])

                cont_by_job: dict[str, dict[str, Any]] = {}
                if has_cont:
                    for crow in db.execute(
                        """SELECT job_id, COUNT(*) AS cnt, MAX(updated_at) AS latest_ts
                           FROM continuation_attempts GROUP BY job_id"""
                    ).fetchall():
                        jid = str(crow["job_id"])
                        latest_state_row = db.execute(
                            """SELECT state, followup_dispatch_id
                               FROM continuation_attempts
                               WHERE job_id=?
                               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                            (jid,),
                        ).fetchone()
                        cont_by_job[jid] = {
                            "attempt_count": int(crow["cnt"]),
                            "latest_state": latest_state_row["state"] if latest_state_row else None,
                            "followup_dispatch_id": (
                                latest_state_row["followup_dispatch_id"] if latest_state_row else None
                            ),
                        }

                rows = db.execute(
                    "SELECT * FROM real_job ORDER BY rowid DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()

                for row in rows:
                    rkeys = set(row.keys())
                    jid = str(row["job_id"])
                    status = str(row["status"])
                    agent = str(row["agent"]) if "agent" in rkeys and row["agent"] else "antigravity"
                    model = row["model"] if "model" in rkeys else None
                    effort = row["effort"] if "effort" in rkeys else None
                    has_proof = bool("origin_proof" in rkeys and row["origin_proof"])
                    deliv_mode = (
                        str(row["delivery_mode"])
                        if "delivery_mode" in rkeys and row["delivery_mode"]
                        else ("mammouth_origin_chat" if has_proof else "pull")
                    )
                    target = _text_orders.target_summary_from_row(row)
                    workspace_path = row["target_workspace_path"] if "target_workspace_path" in rkeys else None
                    routing_source = row["routing_source"] if "routing_source" in rkeys else None
                    conv_id = row["conversation_id"] if "conversation_id" in rkeys else None
                    legacy_ws_status = (
                        row["legacy_workspace_status"] if "legacy_workspace_status" in rkeys else None
                    )

                    launch_obj: dict[str, Any] | None = None
                    if "launch_json" in rkeys and row["launch_json"]:
                        with suppress(ValueError, TypeError):
                            parsed_l = json.loads(row["launch_json"])
                            if isinstance(parsed_l, dict):
                                launch_obj = parsed_l

                    worker_diag = (
                        _text_orders.extract_worker_diagnostic(launch_obj, agent=agent)
                        if status == "running" and launch_obj is not None
                        else None
                    )
                    if worker_diag and worker_diag.get("interactive_login_required"):
                        counts["waiting_for_agent_login"] += 1

                    result_obj: dict[str, Any] | None = None
                    if row["result_json"]:
                        with suppress(ValueError, TypeError):
                            parsed_r = json.loads(row["result_json"])
                            if isinstance(parsed_r, dict):
                                result_obj = parsed_r

                    report_text = (
                        str(result_obj["report"])
                        if isinstance(result_obj, dict) and isinstance(result_obj.get("report"), str)
                        else None
                    )
                    preview = ""
                    if report_text:
                        first_line = next((ln.strip() for ln in report_text.splitlines() if ln.strip()), "")
                        preview = first_line[:120]
                    elif isinstance(result_obj, dict) and isinstance(result_obj.get("reason"), str):
                        preview = result_obj["reason"][:120]

                    if deliv_mode != "mammouth_origin_chat":
                        mm_status = "not_applicable"
                    else:
                        b_info = bindings_by_job.get(jid)
                        n_info = notices_by_job.get(jid)
                        if b_info and b_info["blocked"]:
                            mm_status = "blocked_conflict"
                        elif n_info:
                            mm_status = str(n_info["state"])  # ready | unknown | sent
                        elif b_info and b_info.get("chat_url"):
                            mm_status = "bound_waiting_completion"
                        else:
                            mm_status = "pending_origin_bind"

                    project_display = (
                        (target.get("display_name") if isinstance(target, dict) else None)
                        or (target.get("mcp_project_slug") if isinstance(target, dict) else None)
                        or (target.get("project_id") if isinstance(target, dict) else None)
                        or str(row["project"])
                    )
                    chosen_ws_label = (
                        workspace_path
                        or (target.get("workspace_id") if isinstance(target, dict) else None)
                        or (launch_obj.get("workspace") if isinstance(launch_obj, dict) else None)
                        or ("(ambiguous hold — confirm project)" if legacy_ws_status == "ambiguous_hold" else "(legacy)")
                    )

                    orders_out.append({
                        "job_id": jid,
                        "project": str(row["project"]),
                        "request_key": str(row["request_key"]),
                        "status": status,
                        "agent": agent,
                        "model": model,
                        "effort": effort,
                        "delivery_mode": deliv_mode,
                        "mammouth_delivery_status": mm_status,
                        "mammouth_outcome": outcomes_by_job.get(jid),
                        "project_display": project_display,
                        "chosen_workspace": chosen_ws_label,
                        "workspace_path": workspace_path,
                        "target": target,
                        "routing_source": routing_source,
                        "conversation_id": conv_id,
                        "legacy_workspace_status": legacy_ws_status,
                        "worker_state": worker_diag,
                        "dispatch_id": launch_obj.get("dispatchId") if isinstance(launch_obj, dict) else None,
                        "task_id": launch_obj.get("taskId") if isinstance(launch_obj, dict) else None,
                        "run_id": launch_obj.get("runId") if isinstance(launch_obj, dict) else None,
                        "continuation": cont_by_job.get(jid),
                        "outcome": result_obj.get("outcome") if isinstance(result_obj, dict) else None,
                        "error_type": result_obj.get("error_type") if isinstance(result_obj, dict) else None,
                        "diagnostic_code": result_obj.get("diagnostic_code") if isinstance(result_obj, dict) else None,
                        "needs_relocation": bool(result_obj.get("needs_relocation")) if isinstance(result_obj, dict) else False,
                        "action": (
                            (worker_diag.get("action") if isinstance(worker_diag, dict) else None)
                            or (result_obj.get("action") if isinstance(result_obj, dict) else None)
                        ),
                        "report_preview": preview,
                        "report": report_text,
                        "body_preview": " ".join(str(row["body"]).split())[:140],
                    })

                if "conversation_defaults" in tables:
                    for cd in db.execute(
                        """SELECT * FROM conversation_defaults
                           WHERE orca_project_id IS NOT NULL
                              OR orca_repo_id IS NOT NULL
                              OR target_workspace_selector IS NOT NULL
                           ORDER BY updated_at DESC LIMIT 50"""
                    ).fetchall():
                        conv_out.append({
                            "conversation_id": str(cd["conversation_id"]),
                            "display_name": cd["target_display_name"] or cd["target_mcp_slug"] or cd["orca_project_id"],
                            "project_id": cd["orca_project_id"],
                            "repo_id": cd["orca_repo_id"],
                            "workspace_id": cd["orca_workspace_id"],
                            "workspace_selector": cd["target_workspace_selector"],
                            "path": cd["target_workspace_path"],
                            "kind": cd["target_kind"],
                            "updated_at": datetime.fromtimestamp(float(cd["updated_at"]), UTC).isoformat(),
                        })
        except (sqlite3.Error, OSError) as error:
            return {
                "db_exists": True,
                "db_valid": False,
                "db_error": f"Read-only SQLite inspection failed ({type(error).__name__}): {error}",
                "counts": counts,
                "orders": [],
                "conversation_defaults": [],
            }

        return {
            "db_exists": True,
            "db_valid": True,
            "db_error": None,
            "counts": counts,
            "orders": orders_out,
            "conversation_defaults": conv_out,
        }

    def _build_project_registry(self, resolved: dict[str, Any]) -> Any:
        orca_exe = resolved["orca_exe"]
        if orca_exe is None:
            raise _orca_projects.InvalidProjectPathError(
                "No local Orca CLI executable (orca.exe) is configured or discovered."
            )
        allowed_roots = (
            (resolved["state_root"], self.program_root) if resolved["external_state"] else None
        )
        return _orca_projects.ProjectRegistry(
            orca_exe,
            config_path=resolved["projects_config_path"],
            runtime_root=self.program_root,
            config_root_guard=None if allowed_roots is not None else self.program_root,
            allowed_config_roots=allowed_roots,
            state_root=resolved["state_root"] if resolved["external_state"] else None,
            active_workspace=self.env.get("BRIDGE_TEXT_WORKSPACE", "").strip() or None,
            orders_db=resolved["orders_db"],
            git_executable=self.git_executable,
            orca_env_overrides=dict(self.env),
        )

    def _extract_env_ci(self, var_name: str) -> tuple[bool, str]:
        target = var_name.lower()
        for k, v in self.env.items():
            if isinstance(k, str) and k.lower() == target:
                return True, str(v)
        return False, ""

    def expected_per_user_mingit_dir(self) -> str:
        _, lad_raw = self._extract_env_ci("LOCALAPPDATA")
        cleaned = lad_raw.strip().strip('"')
        if cleaned and not cleaned.startswith(("\\\\", "//")):
            cand = Path(cleaned.replace("/", "\\"))
            if cand.is_absolute() and cand.drive and cand.root == "\\":
                return str(cand / "Programs" / "Git")
        return r"%LOCALAPPDATA%\Programs\Git"

    def _git_override_metadata(self) -> tuple[bool, str | None, str | None]:
        raw_req = self.git_executable.strip() if isinstance(self.git_executable, str) else ""
        if not raw_req or "\x00" in raw_req or raw_req.lower() not in {"git", "git.exe"}:
            return True, "git_executable", raw_req or str(self.git_executable)
        has_env, raw_env = self._extract_env_ci("BRIDGE_GIT_EXE")
        if has_env and raw_env != "":
            return True, "BRIDGE_GIT_EXE", raw_env.strip().strip('"') or "<whitespace>"
        return False, None, None

    def _unprobed_git_status(self) -> dict[str, Any]:
        mingit_dir = self.expected_per_user_mingit_dir()
        mingit_exe = (
            r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"
            if mingit_dir.startswith("%")
            else str(Path(mingit_dir) / "cmd" / "git.exe")
        )
        override_active, override_source, configured_override = self._git_override_metadata()
        return {
            "ok": None,
            "available": None,
            "status": "not_probed",
            "category": "not_probed",
            "reason": None,
            "selection_mode": override_source or "auto",
            "git_exe": None,
            "git_version": None,
            "override_active": override_active,
            "override_source": override_source,
            "configured_override": configured_override,
            "detail": None,
            "official_download_url": _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
            "mingit_target_dir": mingit_dir,
            "mingit_target_exe": mingit_exe,
        }

    def probe_git_status(
        self,
        *,
        force_verify: bool = False,
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Probe local Git CLI availability read-only via `orca_projects.resolve_git_executable` (fail-closed)."""
        resolved = self.resolve_paths()
        allowed_roots = (
            (resolved["state_root"], self.program_root) if resolved["external_state"] else None
        )
        pcfg = None
        with suppress(Exception):
            pcfg = _orca_projects.load_projects_config_readonly(
                resolved["projects_config_path"],
                root=None if allowed_roots is not None else self.program_root,
                allowed_roots=allowed_roots,
                must_exist=False,
            )

        excluded_roots: list[Path] = [Path(resolved["state_root"])]
        if pcfg is not None:
            if pcfg.projects_base:
                excluded_roots.append(Path(pcfg.projects_base))
            if pcfg.default_project is not None and pcfg.default_project.path:
                excluded_roots.append(Path(pcfg.default_project.path))
        _, raw_ws = self._extract_env_ci("BRIDGE_TEXT_WORKSPACE")
        if raw_ws.strip():
            excluded_roots.append(Path(raw_ws.strip()))
        with self._orca_cache_lock:
            cached_snap = self._cached_orca_snapshot
        if isinstance(cached_snap, Mapping) and isinstance(cached_snap.get("projects"), list):
            for entry in cached_snap["projects"]:
                if isinstance(entry, Mapping) and isinstance(entry.get("path"), str) and entry["path"].strip():
                    excluded_roots.append(Path(entry["path"].strip()))

        mingit_dir = self.expected_per_user_mingit_dir()
        mingit_exe = (
            r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe"
            if mingit_dir.startswith("%")
            else str(Path(mingit_dir) / "cmd" / "git.exe")
        )
        override_active, override_source, configured_override = self._git_override_metadata()
        probe_env = dict(self.env)

        try:
            resolved_git_str = _orca_projects.resolve_git_executable(
                self.git_executable,
                base_env=probe_env,
                runtime_root=self.program_root,
                excluded_roots=tuple(excluded_roots),
                timeout=timeout_seconds,
            )
            resolved_git_path = Path(resolved_git_str)
            if force_verify:
                with suppress(OSError, KeyError):
                    st = resolved_git_path.stat()
                    cache_key = (os.path.normcase(str(resolved_git_path)), st.st_mtime_ns, st.st_size)
                    _orca_projects._VERIFIED_GIT_EXE_CACHE.pop(cache_key, None)
            ver_ok, ver_reason, ver_detail = _orca_projects._verify_conventional_git_binary(
                resolved_git_path,
                base_env=probe_env,
                timeout=timeout_seconds,
            )
            if not ver_ok:
                fail_details: dict[str, Any] = {
                    "reason": ver_reason,
                    "git_executable": str(resolved_git_path),
                }
                if override_source is not None:
                    fail_details["source"] = override_source
                raise _orca_projects.GitUnavailableError(ver_detail, details=fail_details)

            result = {
                "ok": True,
                "available": True,
                "status": "available",
                "category": "available",
                "reason": None,
                "selection_mode": override_source or "auto",
                "git_exe": str(resolved_git_path),
                "git_version": ver_detail,
                "override_active": override_active,
                "override_source": override_source,
                "configured_override": configured_override,
                "detail": ver_detail,
                "official_download_url": _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
                "mingit_target_dir": mingit_dir,
                "mingit_target_exe": mingit_exe,
            }
        except _orca_projects.GitUnavailableError as git_err:
            raw_reason = str(git_err.details.get("reason") or git_err.code or "git_not_found")
            err_source = git_err.details.get("source")
            eff_source = str(err_source) if isinstance(err_source, str) and err_source else override_source
            is_override = bool(
                override_active
                or eff_source in {"BRIDGE_GIT_EXE", "git_executable"}
                or raw_reason in {"git_override_invalid", "git_override_reparse_rejected"}
            )
            err_exe = git_err.details.get("git_executable")
            eff_configured = (
                (
                    configured_override
                    or (str(err_exe).strip() if isinstance(err_exe, str) and str(err_exe).strip() else None)
                )
                if is_override
                else None
            )
            if is_override:
                if raw_reason == "git_override_reparse_rejected":
                    category = "override_reparse"
                elif raw_reason == "git_not_found":
                    category = "override_missing"
                elif raw_reason in {"git_unlaunchable", "git_timeout"}:
                    category = "override_unlaunchable"
                else:
                    category = "override_invalid"
            else:
                if raw_reason == "git_timeout":
                    category = "timeout"
                elif raw_reason == "git_unlaunchable":
                    category = "unlaunchable"
                else:
                    category = "missing"
            result = {
                "ok": False,
                "available": False,
                "status": category,
                "category": category,
                "reason": raw_reason,
                "selection_mode": eff_source or "auto",
                "git_exe": None,
                "git_version": None,
                "override_active": is_override,
                "override_source": eff_source,
                "configured_override": eff_configured,
                "detail": str(git_err),
                "official_download_url": _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
                "mingit_target_dir": mingit_dir,
                "mingit_target_exe": mingit_exe,
            }

        with self._orca_cache_lock:
            self._cached_git_status = dict(result)
        return result

    def collect_snapshot(
        self,
        *,
        refresh_orca: bool = False,
        probe_http: bool = True,
        order_limit: int = 100,
        skip_external_probes: bool = False,
        _preprobed_git: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Collect a complete, secret-free status snapshot from shared backend config/SQLite/Orca."""
        resolved = self.resolve_paths()
        now_mono = float(self._monotonic_fn())
        with self._orca_cache_lock:
            probe_epoch = self._orca_cache_epoch
            cached_at = self._cached_orca_at
        should_query_orca = (not skip_external_probes) and (
            refresh_orca
            or cached_at == 0.0
            or (now_mono - cached_at) >= self.orca_cache_ttl_seconds
        )
        if skip_external_probes:
            probe_http = False

        # 1. Projects config (always fresh from disk, zero subprocesses)
        allowed_roots = (
            (resolved["state_root"], self.program_root) if resolved["external_state"] else None
        )
        pcfg = None
        pcfg_error: str | None = None
        try:
            pcfg = _orca_projects.load_projects_config_readonly(
                resolved["projects_config_path"],
                root=None if allowed_roots is not None else self.program_root,
                allowed_roots=allowed_roots,
                must_exist=False,
            )
        except Exception as error:
            pcfg_error = str(error)

        projects_base = pcfg.projects_base if pcfg is not None else None
        if not projects_base:
            base_status = "not_configured"
        else:
            bp = Path(projects_base)
            base_status = "ready" if (bp.is_dir() and not _is_reparse_entry(bp)) else "missing"

        # 2. Optional Orca live runtime & project registry query (cheap single-shot probe; cached between fast SQLite ticks)
        orca_rt: dict[str, Any] | None = None
        orca_snap: dict[str, Any] | None = None
        orca_err: str | None = None
        if should_query_orca:
            if resolved["orca_exe"] is not None:
                rt_status = _user_config._probe_orca_runtime_status(
                    resolved["orca_exe"],
                    env=self.env,
                    timeout_seconds=self.orca_status_timeout_seconds,
                    retry_transient=False,
                    status_runner_fn=self._status_runner_fn,
                    monotonic_fn=self._monotonic_fn,
                    sleep_fn=self._sleep_fn,
                )
                if rt_status.get("reachable") and self._orca_cache_epoch == probe_epoch:
                    try:
                        reg = self._build_project_registry(resolved)
                        probed_snap = reg.list_projects()
                        probed_err = None
                    except Exception as error:
                        probed_snap = None
                        probed_err = str(error)
                else:
                    probed_snap = None
                    probed_err = rt_status.get("action")
            else:
                rt_status = {
                    "status": "executable_not_found",
                    "readiness": "missing_cli",
                    "raw_status": "executable_not_found",
                    "running": False,
                    "restarting": False,
                    "reachable": False,
                    "transient": False,
                    "can_start_orca": False,
                    "runtime_id": None,
                    "action": "Install Orca or select orca.exe path in Settings.",
                }
                probed_snap = None
                probed_err = "Orca CLI not configured."

            # Guard against stale overwrites: commit only if no newer config/Orca mutation invalidated the cache epoch.
            with self._orca_cache_lock:
                if self._orca_cache_epoch == probe_epoch:
                    self._cached_orca_runtime = rt_status
                    self._cached_orca_snapshot = probed_snap
                    self._cached_orca_error = probed_err
                    self._cached_orca_at = float(self._monotonic_fn())
                    orca_rt = rt_status
                    orca_snap = probed_snap
                    orca_err = probed_err
                else:
                    orca_rt = self._cached_orca_runtime or rt_status
                    orca_snap = self._cached_orca_snapshot
                    orca_err = self._cached_orca_error
        else:
            with self._orca_cache_lock:
                orca_rt = self._cached_orca_runtime
                orca_snap = self._cached_orca_snapshot
                orca_err = self._cached_orca_error
            if orca_rt is None and skip_external_probes:
                orca_rt = {
                    "status": "not_probed",
                    "readiness": "not_probed",
                    "running": None,
                    "reachable": None,
                    "runtime_id": None,
                }
        registered_projects = (
            list(orca_snap.get("projects", []))
            if isinstance(orca_snap, dict) and isinstance(orca_snap.get("projects"), list)
            else []
        )

        git_info: dict[str, Any]
        if isinstance(_preprobed_git, Mapping):
            git_info = dict(_preprobed_git)
            with self._orca_cache_lock:
                if self._orca_cache_epoch == probe_epoch:
                    self._cached_git_status = dict(git_info)
        elif should_query_orca:
            git_info = self.probe_git_status(force_verify=False)
        else:
            with self._orca_cache_lock:
                cached_git = dict(self._cached_git_status) if self._cached_git_status is not None else None
            git_info = cached_git if cached_git is not None else self._unprobed_git_status()

        effective_connector_project = resolved["connector_project"]
        if (
            "ORCA_MCP_PROJECT" not in self.env
            and pcfg is not None
            and pcfg.default_project is not None
        ):
            effective_connector_project = pcfg.default_project.mcp_project_slug
        # 3. Effective chosen default workspace / project (never crashes on GitUnavailableError)
        default_rec = pcfg.default_project.to_dict() if (pcfg is not None and pcfg.default_project is not None) else None
        matched_live: dict[str, Any] | None = None
        chosen_workspace: dict[str, Any]
        if default_rec is not None:
            disk_env = dict(self.env)
            raw_git_req = self.git_executable.strip() if isinstance(self.git_executable, str) else ""
            if raw_git_req.lower() not in {"git", "git.exe"} and not self._extract_env_ci("BRIDGE_GIT_EXE")[0]:
                disk_env["BRIDGE_GIT_EXE"] = self.git_executable
            disk_check = _user_config.inspect_project_record_disk_readonly(
                default_rec,
                projects_base=projects_base,
                program_root=self.program_root,
                env=disk_env,
                git_timeout_seconds=4.0,
                probe_git_tools=not skip_external_probes,
            )
            disk_avail = disk_check["availability"]
            matched_live = (
                _orca_projects.match_project_by_pinned_identity(
                    orca_snap,
                    repo_id=default_rec["repo_id"],
                    project_id=default_rec["project_id"],
                    setup_id=default_rec.get("setup_id"),
                    workspace_id=default_rec["workspace_id"],
                    workspace_identity_key=default_rec.get("workspace_identity_key"),
                    workspace_selector=default_rec["workspace_selector"],
                    path=default_rec["path"],
                    kind=default_rec["kind"],
                )
                if isinstance(orca_snap, dict)
                else None
            )
            unavail_reason: str | None = None
            unavail_prompt: str | None = None
            if isinstance(orca_snap, dict):
                if matched_live is None:
                    avail = "disappeared"
                    reloc = orca_snap.get("default_project_relocation_prompt") or disk_check["relocation_prompt"]
                elif matched_live.get("availability") == "disappeared" or disk_avail == "disappeared":
                    avail = "disappeared"
                    reloc = matched_live.get("relocation_prompt") or disk_check["relocation_prompt"]
                elif matched_live.get("availability") == "tool_unavailable" or disk_avail == "tool_unavailable":
                    avail = "tool_unavailable"
                    reloc = None
                    unavail_reason = str(
                        matched_live.get("unavailable_reason") or disk_check["unavailable_reason"] or "git_not_found"
                    )
                    unavail_prompt = matched_live.get("unavailable_prompt") or disk_check["unavailable_prompt"]
                else:
                    avail = "available"
                    reloc = None
            else:
                avail = disk_avail
                if avail == "disappeared":
                    reloc = (
                        disk_check["relocation_prompt"]
                        or f"Default project directory missing or changed at '{default_rec['path']}'."
                    )
                elif avail == "tool_unavailable":
                    reloc = None
                    unavail_reason = str(disk_check["unavailable_reason"] or "git_not_found")
                    unavail_prompt = disk_check["unavailable_prompt"]
                else:
                    reloc = None
            chosen_workspace = {
                "source": "user_default",
                "display_name": default_rec["display_name"],
                "project_id": default_rec["project_id"],
                "repo_id": default_rec["repo_id"],
                "setup_id": default_rec.get("setup_id"),
                "workspace_id": default_rec["workspace_id"],
                "workspace_identity_key": default_rec.get("workspace_identity_key"),
                "workspace_selector": default_rec["workspace_selector"],
                "path": default_rec["path"],
                "kind": default_rec["kind"],
                "availability": avail,
                "needs_relocation": avail == "disappeared",
                "relocation_prompt": reloc,
                "unavailable_reason": unavail_reason,
                "unavailable_prompt": unavail_prompt,
            }
        else:
            env_ws = self.env.get("BRIDGE_TEXT_WORKSPACE", "").strip()
            if env_ws:
                ws_p = Path(env_ws)
                chosen_workspace = {
                    "source": "legacy_env_workspace",
                    "display_name": ws_p.name or env_ws,
                    "project_id": None,
                    "repo_id": None,
                    "workspace_id": None,
                    "workspace_selector": f"path:{ws_p.as_posix()}",
                    "path": str(ws_p),
                    "kind": None,
                    "availability": "available" if ws_p.is_dir() else "disappeared",
                    "relocation_prompt": None if ws_p.is_dir() else f"Workspace does not exist: {ws_p}",
                }
            else:
                chosen_workspace = {
                    "source": "unselected",
                    "display_name": None,
                    "project_id": None,
                    "repo_id": None,
                    "workspace_id": None,
                    "workspace_selector": None,
                    "path": None,
                    "kind": None,
                    "availability": "unselected",
                    "relocation_prompt": None,
                }

        # 4. Mammouth delivery settings (read-only)
        try:
            delivery_info = _user_config.load_delivery_settings_readonly(
                config_path=self.user_config_path if resolved["user_config"] is not None else None,
                state_dir=resolved["state_root"] if resolved["external_state"] else None,
                program_root=self.program_root,
                env=self.env,
            )
        except _user_config.UserConfigError as deliv_err:
            delivery_info = {
                "ok": False,
                "user_config_path": str(self.user_config_path) if self.user_config_path else None,
                "user_config_loaded": False,
                "delivery_enabled": False,
                "configured_in_user_config": None,
                "env_override_active": False,
                "delivery_config_path": str(resolved["orders_dir"] / "delivery-config.json"),
                "delivery_config_exists": False,
                "delivery_config_valid": False,
                "delivery_config_error": str(deliv_err),
                "chats": [],
                "connector": _user_config.DEFAULT_MAMMOUTH_CONNECTOR,
                "runtime_readiness": _user_config.inspect_delivery_runtime_readiness(program_root=self.program_root),
            }

        # 5. Orders & job status (read-only SQLite)
        orders_info = self.read_orders_readonly(resolved["orders_db"], limit=order_limit)

        # 6. Backend service liveness (non-creating lease probes + optional loopback HTTP 401 probe)
        server_lease_held = probe_lease_held_readonly(resolved["orders_dir"] / "server-lease.sqlite3")
        worker_lease_held = probe_lease_held_readonly(resolved["orders_dir"] / "worker-lease.sqlite3")
        profile_lease_held = probe_lease_held_readonly(resolved["browser_dir"] / "profile-lease.sqlite3")
        http_info = (
            probe_loopback_mcp_auth_gate(resolved["port"])
            if probe_http
            else {"listening": None, "auth_gate_401": None, "status_code": None}
        )
        backend_running = bool(server_lease_held or http_info.get("auth_gate_401"))

        # 7. Onboarding & credential diagnostics (reuse cached Orca status so no duplicate subprocesses)
        lang_info = resolved["ui_language"]
        eff_lang = str(lang_info["effective"])
        doctor = _user_config.diagnose_user_environment(
            config_path=self.user_config_path,
            program_root=self.program_root,
            state_dir_override=resolved["state_root"],
            projects_config_override=resolved["projects_config_path"],
            explicit_orca_exe=self._explicit_orca_exe,
            registry_hints=self.registry_hints,
            probe_orca_runtime=False,
            probe_projects=False,
            probe_git_tools=not skip_external_probes,
            probe_quota_clis=False,
            env=self.env,
            windows_languages=self.windows_languages,
        )
        issues = list(doctor.get("issues", []))
        if (
            default_rec is not None
            and isinstance(orca_snap, dict)
            and chosen_workspace.get("availability") == "disappeared"
            and matched_live is None
        ):
            issues = [i for i in issues if i.get("code") != "default_project_git_unavailable"]
            if not any(i.get("code") == "default_project_disappeared" for i in issues):
                issues.append({
                    "severity": "warning",
                    "code": "default_project_disappeared",
                    "project_id": default_rec.get("project_id"),
                    "display_name": default_rec.get("display_name"),
                    "path": default_rec.get("path"),
                    "message": chosen_workspace.get("relocation_prompt")
                    or f"Configured default project '{default_rec['display_name']}' is no longer registered in Orca.",
                    "action": "Restore or re-register the folder, relocate it via 'orca_projects.py relocate', or select another default project.",
                })
        elif chosen_workspace.get("availability") == "tool_unavailable" and not any(
            i.get("code") == "default_project_git_unavailable" for i in issues
        ):
            cw_reason = str(chosen_workspace.get("unavailable_reason") or "git_not_found")
            cw_guidance = _user_config.format_git_tool_unavailable_guidance(
                display_name=chosen_workspace.get("display_name"),
                path=chosen_workspace.get("path"),
                unavailable_reason=cw_reason,
                language=eff_lang,
            )
            issues.append({
                "severity": "warning",
                "code": "default_project_git_unavailable",
                "project_id": chosen_workspace.get("project_id"),
                "display_name": chosen_workspace.get("display_name"),
                "path": chosen_workspace.get("path"),
                "unavailable_reason": cw_reason,
                "message": chosen_workspace.get("unavailable_prompt") or cw_guidance,
                "localized_message": cw_guidance,
                "action": cw_guidance,
            })
        if self.startup_path_error and not any(i.get("code") == "startup_path_error" for i in issues):
            issues.append({
                "severity": "error",
                "code": "startup_path_error",
                "message": self.startup_path_error,
                "action": "Initialize per-user setup or choose a valid non-reparse user-config.json / state_dir path.",
            })
        if pcfg_error and not any(i.get("code") == "invalid_projects_config" for i in issues):
            issues.append({
                "severity": "error",
                "code": "invalid_projects_config",
                "message": pcfg_error,
                "action": f"Fix or recreate '{resolved['projects_config_path']}'.",
            })
        if orca_rt and orca_rt.get("status") not in ("ready", "not_probed"):
            issues.append({
                "severity": "warning",
                "code": f"orca_runtime_{orca_rt.get('status')}",
                "readiness": _user_config.infer_orca_readiness_category(orca_rt),
                "message": orca_rt.get("action") or "Orca runtime is not reachable.",
                "action": orca_rt.get("action") or "Start Orca for this Windows user.",
            })
        emitted_git_pids = {
            str(i.get("project_id") or "")
            for i in issues
            if i.get("code") in ("default_project_git_unavailable", "registered_project_git_unavailable")
        }
        for p in registered_projects:
            if not isinstance(p, dict):
                continue
            if p.get("availability") == "disappeared":
                issues.append({
                    "severity": "warning",
                    "code": "registered_project_disappeared",
                    "message": p.get("relocation_prompt") or f"Registered project '{p.get('display_name')}' disappeared.",
                    "action": "Relocate the disappeared project to its moved folder or restore it.",
                })
            elif p.get("availability") == "tool_unavailable":
                pid = str(p.get("project_id") or "")
                if pid not in emitted_git_pids:
                    p_reason = str(p.get("unavailable_reason") or "git_not_found")
                    p_guidance = _user_config.format_git_tool_unavailable_guidance(
                        display_name=p.get("display_name"),
                        path=p.get("path"),
                        unavailable_reason=p_reason,
                        language=eff_lang,
                    )
                    issues.append({
                        "severity": "warning",
                        "code": "registered_project_git_unavailable",
                        "project_id": p.get("project_id"),
                        "display_name": p.get("display_name"),
                        "path": p.get("path"),
                        "unavailable_reason": p_reason,
                        "message": p.get("unavailable_prompt") or p_guidance,
                        "localized_message": p_guidance,
                        "action": p_guidance,
                    })
                    emitted_git_pids.add(pid)

        counts = orders_info["counts"]
        rt_category = _user_config.infer_orca_readiness_category(orca_rt)
        has_attention = bool(
            counts["ambiguous_hold"] > 0
            or counts["waiting_for_agent_login"] > 0
            or chosen_workspace["availability"] in ("disappeared", "tool_unavailable")
            or any(isinstance(p, dict) and p.get("availability") == "tool_unavailable" for p in registered_projects)
            or rt_category in ("access_denied", "invalid_response")
            or any(i.get("severity") == "error" for i in issues)
        )
        if has_attention:
            badge = "attention"
        elif counts["running"] > 0 or counts["queued"] > 0:
            badge = "active"
        elif backend_running:
            badge = "ready"
        else:
            badge = "offline"
        ws_short = chosen_workspace["display_name"] or _user_config.ui_label("tray.tooltip_ws_unselected", language=eff_lang)
        srv_short = _user_config.ui_label(
            "tray.tooltip_srv_running" if backend_running else "tray.tooltip_srv_idle",
            language=eff_lang,
        )
        tooltip = _user_config.ui_label(
            "tray.tooltip_format",
            language=eff_lang,
            server_status=srv_short,
            running=counts["running"],
            queued=counts["queued"],
            completed=counts["completed"],
            workspace=ws_short,
        )[:127]

        return {
            "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "has_scheduler": False,
            "platform": inspect_win32_desktop_environment(),
            "ui_language": lang_info,
            "badge": badge,
            "tooltip": tooltip,
            "backend": {
                "running": backend_running,
                "server_lease_held": server_lease_held,
                "worker_lease_held": worker_lease_held,
                "delivery_profile_lease_held": profile_lease_held,
                "port": resolved["port"],
                "mcp_url": f"http://127.0.0.1:{resolved['port']}/mcp",
                "connector_project": effective_connector_project,
                "http_probe": http_info,
            },
            "paths": {
                "program_root": str(self.program_root),
                "user_config_path": str(self.user_config_path) if self.user_config_path else None,
                "user_config_loaded": resolved["user_config"] is not None,
                "user_config_error": resolved["user_config_error"],
                "state_dir": str(resolved["state_root"]),
                "external_state": resolved["external_state"],
                "orders_db": str(resolved["orders_db"]),
                "projects_config_path": str(resolved["projects_config_path"]),
            },
            "credential": doctor.get("credential", {}),
            "orca": {
                "selection_mode": resolved["orca_resolution"]["selection_mode"],
                "configured_path": resolved["orca_resolution"]["configured_path"],
                "effective_path": str(resolved["orca_exe"]) if resolved["orca_exe"] else None,
                "path_status": resolved["orca_resolution"]["path_status"],
                "official_source": _user_config.official_orca_install_source(env=self.env),
                "runtime": orca_rt,
                "list_error": orca_err,
            },
            "git": git_info,
            "projects": {
                "projects_base": projects_base,
                "projects_base_status": base_status,
                "default_project": default_rec,
                "chosen_workspace": chosen_workspace,
                "registered_projects": registered_projects,
                "config_error": pcfg_error,
            },
            "delivery": delivery_info,
            "orders": orders_info,
            "issues": issues,
        }

    # --- Shared-backend settings mutations (no custom file formats; atomic round-trip) ---

    def ensure_user_config_initialized(self, *, force_reinit: bool = False) -> Path:
        if not force_reinit and self.user_config_path is not None and self.user_config_path.is_file():
            try:
                _user_config.load_user_config_readonly(self.user_config_path, must_exist=True, env=self.env)
                self.startup_path_error = None
                return self.user_config_path
            except _user_config.UserConfigError:
                if not force_reinit:
                    raise
        target_cfg = self.user_config_path
        if force_reinit and target_cfg is not None and target_cfg.is_file():
            backup = target_cfg.with_name(
                f"{target_cfg.name}.bak-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
            )
            with suppress(OSError):
                os.replace(target_cfg, backup)
        valid_explicit_orca: str | None = None
        if self._explicit_orca_exe:
            with suppress(_user_config.UserConfigError):
                valid_explicit_orca = str(_user_config.validate_manual_orca_exe(self._explicit_orca_exe))
        receipt = _user_config.initialize_user_setup(
            config_path=target_cfg,
            state_dir=self.explicit_state_dir,
            orca_exe=valid_explicit_orca,
            program_root=self.program_root,
            env=self.env,
        )
        self.user_config_path = Path(receipt["user_config_path"])
        self.startup_path_error = None
        self._invalidate_orca_cache()
        return self.user_config_path

    def save_projects_base(self, path: Path | str | None, *, create_if_missing: bool = True) -> dict[str, Any]:
        resolved = self.resolve_paths()
        reg = self._build_project_registry(resolved)
        out = reg.set_projects_base(path, create_if_missing=create_if_missing)
        self._invalidate_orca_cache()
        return out

    def save_default_project(self, selector: str) -> dict[str, Any]:
        resolved = self.resolve_paths()
        reg = self._build_project_registry(resolved)
        out = reg.set_default_project(selector)
        self._invalidate_orca_cache()
        return out

    def create_project(
        self,
        name: str,
        *,
        initial_branch: str = _orca_projects.DEFAULT_INITIAL_BRANCH,
        select_as_default: bool = False,
    ) -> dict[str, Any]:
        resolved = self.resolve_paths()
        reg = self._build_project_registry(resolved)
        out = reg.create_project(
            name,
            initial_branch=initial_branch,
            select_as_default=select_as_default,
        )
        self._invalidate_orca_cache()
        return out

    def adopt_project(
        self,
        path: Path | str,
        *,
        expected_kind: str = "auto",
        select_as_default: bool = False,
    ) -> dict[str, Any]:
        resolved = self.resolve_paths()
        reg = self._build_project_registry(resolved)
        out = reg.adopt_project(
            path,
            expected_kind=expected_kind,
            select_as_default=select_as_default,
        )
        self._invalidate_orca_cache()
        return out

    def relocate_project(self, disappeared_selector: str, new_path: Path | str) -> dict[str, Any]:
        resolved = self.resolve_paths()
        reg = self._build_project_registry(resolved)
        out = reg.relocate_project(disappeared_selector, new_path)
        self._invalidate_orca_cache()
        return out

    def save_mammouth_delivery(
        self,
        *,
        enabled: bool,
        chats: Sequence[str] | None = None,
        connector: str | None = None,
        require_runtime_deps: bool = False,
    ) -> dict[str, Any]:
        if self.env.get("BRIDGE_TEXT_DELIVERY_CONFIG", "").strip():
            raise _user_config.UserConfigError(
                "BRIDGE_TEXT_DELIVERY_CONFIG environment variable is set on this process; unset it or use per-user user-config.json to toggle Mammouth delivery dynamically.",
                code="delivery_env_locked",
            )
        cfg_path = self.ensure_user_config_initialized()
        return _user_config.update_delivery_settings(
            cfg_path,
            enabled=enabled,
            chats=chats,
            connector=connector,
            require_runtime_deps=require_runtime_deps,
            program_root=self.program_root,
            env=self.env,
        )

    def save_orca_selection(
        self,
        *,
        manual_path: Path | str | None = None,
        auto: bool = False,
    ) -> dict[str, Any]:
        cfg_path = self.ensure_user_config_initialized()
        out = _user_config.update_orca_selection(
            cfg_path,
            manual_path=manual_path,
            auto=auto,
            program_root=self.program_root,
            env=self.env,
        )
        self._explicit_orca_exe = None
        self._invalidate_orca_cache()
        return out

    def retry_orca_discovery(
        self,
        *,
        probe_runtime: bool = True,
        retry_transient_runtime: bool = True,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        cfg_path = self.ensure_user_config_initialized()
        self._explicit_orca_exe = None
        start_epoch = self._invalidate_orca_cache()
        out = _user_config.retry_orca_discovery(
            config_path=cfg_path,
            program_root=self.program_root,
            env=self.env,
            registry_hints=self.registry_hints,
            probe_runtime=probe_runtime,
            retry_transient_runtime=retry_transient_runtime,
            status_runner_fn=self._status_runner_fn,
            monotonic_fn=self._monotonic_fn,
            sleep_fn=self._sleep_fn,
            cancel_check=cancel_check,
            persist=True,
            switch_to_auto_if_found=True,
        )
        cancelled = bool(
            (cancel_check is not None and cancel_check())
            or (isinstance(out.get("runtime"), Mapping) and out["runtime"].get("cancelled"))
        )
        if not cancelled and self._orca_cache_epoch == start_epoch:
            if probe_runtime and out.get("found") and isinstance(out.get("runtime"), Mapping):
                self.apply_probed_orca_runtime(out["runtime"], refresh_projects_if_ready=True)
            else:
                self._invalidate_orca_cache()
        return out

    def open_official_orca_download_page(
        self,
        *,
        consent: bool,
        page: str = "download",
        open_url_fn: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        target_page = "releases" if page == "releases" else "download"
        return _user_config.open_official_orca_download_page(
            consent=consent,
            page=target_page,  # type: ignore[arg-type]
            open_url_fn=open_url_fn,
        )

    def open_official_git_download_page(
        self,
        *,
        consent: bool,
        open_url_fn: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        return _user_config.open_official_git_download_page(
            consent=consent,
            open_url_fn=open_url_fn,
        )

    def save_ui_language(self, language: str) -> dict[str, Any]:
        cfg_path = self.ensure_user_config_initialized()
        return _user_config.update_ui_language(
            cfg_path,
            language,
            env=self.env,
            windows_languages=self.windows_languages,
        )

    def copy_bearer_token_to_clipboard(
        self,
        *,
        clipboard_fn: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        cfg_path = self.ensure_user_config_initialized()
        return _user_config.copy_bearer_token_to_clipboard(
            cfg_path,
            env=self.env,
            clipboard_fn=clipboard_fn,
        )


# ---------------------------------------------------------------------------
# Focus-Safe Windows System Tray + Tkinter `ttk` Status & Settings UI
# ---------------------------------------------------------------------------


def _run_background_git_probe_task(
    backend: TrayStatusBackend,
    *,
    req_epoch: int,
    cancel_state: Mapping[str, Any],
    refresh_projects: bool,
    had_tool_unavailable: bool,
    prev_available: bool | None,
) -> dict[str, Any]:
    """Pure-Python background worker for Git probing (holds zero references to Tk or UI objects)."""

    def _is_cancelled() -> bool:
        return bool(cancel_state.get("closing")) or int(cancel_state.get("epoch", 0)) != req_epoch

    if _is_cancelled():
        return {"cancelled": True}
    git_res = backend.probe_git_status(force_verify=bool(refresh_projects))
    if _is_cancelled():
        return {"cancelled": True, "git": git_res}
    should_refresh_projects = bool(refresh_projects) or bool(
        (git_res.get("available") is True and had_tool_unavailable)
        or (prev_available is not None and prev_available != git_res.get("available"))
    )
    snap: dict[str, Any] | None = None
    if should_refresh_projects:
        backend._invalidate_orca_cache()
        if _is_cancelled():
            return {"cancelled": True, "git": git_res}
        snap = backend.collect_snapshot(
            refresh_orca=True,
            probe_http=False,
            _preprobed_git=git_res,
        )
    return {
        "cancelled": _is_cancelled(),
        "git": git_res,
        "snapshot": snap,
        "refresh_projects": bool(refresh_projects),
    }


def _run_background_orca_retry_task(
    backend: TrayStatusBackend,
    *,
    req_epoch: int,
    cancel_state: Mapping[str, Any],
) -> dict[str, Any]:
    """Pure-Python background worker for Orca discovery retry (holds zero references to Tk or UI objects)."""
    return backend.retry_orca_discovery(
        probe_runtime=True,
        retry_transient_runtime=True,
        cancel_check=lambda: bool(cancel_state.get("closing")) or int(cancel_state.get("epoch", 0)) != req_epoch,
    )


def _current_user_git_dir(status):
    """Only offer the verified cmd folder in the current Windows profile."""
    if os.name != "nt" or not status or status.get("available") is not True:
        return None
    folder = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x001C, None, 0, folder) != 0:
        return None
    target = Path(folder.value) / "Programs" / "Git" / "cmd"
    if (not target.is_absolute() or target.drive.startswith("\\\\")
            or any(c in str(target) for c in ";%")
            or Path(status.get("git_exe") or "") != target / "git.exe"
            or _orca_projects._path_reparse_segment(target / "git.exe") is not None):
        return None
    return target


def _append_git_cmd(reg, target: Path) -> bool:
    # Preserve the original value, variable references, type and search order.
    with reg.OpenKey(reg.HKEY_CURRENT_USER, "Environment", 0,
                     reg.KEY_QUERY_VALUE | reg.KEY_SET_VALUE) as key:
        def read():
            try:
                return reg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                return "", reg.REG_EXPAND_SZ

        raw, kind = read()
        if (kind not in (reg.REG_SZ, reg.REG_EXPAND_SZ) or not isinstance(raw, str)
                or any(c in raw for c in "\x00\r\n") or raw.count('"') % 2):
            raise ValueError("Unsupported user PATH")
        for part in raw.split(";"):
            entry = part.strip().strip('"')
            if kind == reg.REG_EXPAND_SZ:
                entry = os.path.expandvars(entry)
            if entry and Path(entry) == target:
                return False
        new = raw + (";" if raw and not raw.endswith(";") else "") + str(target)
        if len(new.encode("utf-16-le")) >= 65534 or read() != (raw, kind):
            raise ValueError("Invalid or concurrently modified user PATH")
        reg.SetValueEx(key, "Path", 0, kind, new)
        if read() != (new, kind):
            raise OSError("User PATH readback failed")
        return True


def _notify_user_environment():
    # Running applications retain their old environment. Notify Explorer so a
    # new desktop launch can inherit the change without changing this process.
    send = ctypes.WinDLL("user32").SendMessageTimeoutW
    send.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPCWSTR, wt.UINT, wt.UINT,
                     ctypes.POINTER(ctypes.c_size_t)]
    send.restype = ctypes.c_ssize_t
    return bool(send(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1500, None))


class GitGuidanceWindow:
    """Nonmodal, focus-safe Git for Windows & per-user portable MinGit guidance helper window."""

    def __init__(self, app: AgentBridgeTrayApp):
        self.app = app
        self._tk = app._tk
        self._ttk = app._ttk
        self.is_closed: bool = False
        self._status_mode: str = "probing"
        self.last_git_status: dict[str, Any] | None = None
        self.last_browser_result: dict[str, Any] | None = None
        self._lang_display_to_code: dict[str, str] = {}
        self._browser_lbl_packed: bool = False

        self.window = self._tk.Toplevel(app.root)
        self.window.withdraw()
        self.window.title(app._t("git.guidance.window_title"))
        self.window.geometry("760x560")
        self.window.minsize(640, 440)

        self._build_ui()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.update_idletasks()

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk
        t = self.app._t

        outer = ttk.Frame(self.window, padding=10)
        outer.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        header_row = ttk.Frame(outer)
        header_row.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        self.lbl_header = ttk.Label(
            header_row,
            text=t("git.guidance.header"),
            font=("Segoe UI", 11, "bold"),
            wraplength=430,
            justify=tk.LEFT,
        )
        self.lbl_header.pack(side=tk.LEFT, anchor="w")

        lang_bar = ttk.Frame(header_row)
        lang_bar.pack(side=tk.RIGHT, anchor="ne")
        self.lbl_lang = ttk.Label(lang_bar, text=t("git.guidance.language_label"))
        self.lbl_lang.pack(side=tk.LEFT, padx=(6, 4))
        self.var_language = tk.StringVar(master=self.window, value="")
        self.cb_language = ttk.Combobox(
            lang_bar,
            textvariable=self.var_language,
            state="readonly",
            width=26,
        )
        self.cb_language.pack(side=tk.LEFT)
        self.cb_language.bind("<<ComboboxSelected>>", self._on_language_selected)
        self._refresh_language_selector()

        self.when_box = ttk.LabelFrame(outer, text=t("git.guidance.when_needed_title"), padding=6)
        self.when_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        self.lbl_when_body = ttk.Label(
            self.when_box,
            text=t("git.guidance.when_needed_body"),
            style="Sub.TLabel",
            wraplength=700,
            justify=tk.LEFT,
        )
        self.lbl_when_body.pack(side=tk.TOP, anchor="w")

        self.status_box = ttk.LabelFrame(outer, text=t("git.guidance.status_box_title"), padding=6)
        self.status_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        self.var_git_status = tk.StringVar(master=self.window, value=t("git.guidance.status_probing"))
        self.lbl_git_status = ttk.Label(
            self.status_box,
            textvariable=self.var_git_status,
            font=("Segoe UI", 9, "bold"),
            foreground="#0F766E",
            wraplength=700,
            justify=tk.LEFT,
        )
        self.lbl_git_status.pack(side=tk.TOP, anchor="w")
        self.var_browser_status = tk.StringVar(master=self.window, value="")
        self.lbl_browser_status = ttk.Label(
            self.status_box,
            textvariable=self.var_browser_status,
            style="Sub.TLabel",
            wraplength=700,
            justify=tk.LEFT,
        )

        self.inst_box = ttk.LabelFrame(outer, text=t("git.guidance.instructions_box_title"), padding=6)
        self.inst_box.pack(side=tk.TOP, fill=tk.BOTH, expand=True, pady=(0, 8))
        inst_inner = ttk.Frame(self.inst_box)
        inst_inner.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.txt_instructions = tk.Text(
            inst_inner,
            height=8,
            wrap=tk.WORD,
            font=("Segoe UI", 9),
        )
        iscroll = ttk.Scrollbar(inst_inner, orient=tk.VERTICAL, command=self.txt_instructions.yview)
        self.txt_instructions.configure(yscrollcommand=iscroll.set, state=tk.DISABLED)
        self.txt_instructions.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        iscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._write_instructions()

        btn_row = ttk.Frame(outer)
        btn_row.pack(side=tk.TOP, fill=tk.X)
        self.btn_open_download = ttk.Button(
            btn_row,
            text=t("git.guidance.btn_open_download"),
            command=self.action_open_download_page,
        )
        self.btn_open_download.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_recheck = ttk.Button(
            btn_row,
            text=t("git.guidance.btn_recheck"),
            command=self.action_recheck,
        )
        self.btn_recheck.pack(side=tk.LEFT)
        self.btn_user_path = ttk.Button(
            btn_row, text=t("git.guidance.btn_user_path"), state=tk.DISABLED,
            command=self.action_user_path,
        )
        self.btn_user_path.pack(side=tk.LEFT, padx=(6, 0))
        self.btn_close = ttk.Button(
            btn_row,
            text=t("git.guidance.btn_close"),
            command=self.close,
        )
        self.btn_close.pack(side=tk.RIGHT)

    def _refresh_language_selector(self) -> None:
        if self.is_closed:
            return
        items = self.app._language_option_items()
        self._lang_display_to_code = {label: code for code, label in items}
        labels_list = [label for _, label in items]
        self.cb_language.configure(values=labels_list)
        selected_label = next(
            (label for code, label in items if code == self.app.ui_language_setting),
            labels_list[0],
        )
        self.var_language.set(selected_label)

    def _on_language_selected(self, _event=None) -> None:
        if self.is_closed or self.app.is_closing:
            return
        chosen_label = self.var_language.get()
        code = self._lang_display_to_code.get(chosen_label)
        if code:
            self.app._ui_save_language(code)

    def _write_instructions(self) -> None:
        if self.is_closed:
            return
        body = self.app._t(
            "git.guidance.instructions_body",
            url=_user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
            path=self.app.backend.expected_per_user_mingit_dir(),
        )
        self.app._write_readonly_text(self.txt_instructions, body)

    def get_instructions_text(self) -> str:
        return self.txt_instructions.get("1.0", "end-1c")

    def set_probing_state(self, probing: bool) -> None:
        if self.is_closed or self.app.is_closing:
            return
        if probing:
            self._status_mode = "probing"
            self.btn_user_path.configure(state=self._tk.DISABLED)
            self.var_git_status.set(self.app._t("git.guidance.status_probing"))
            self.lbl_git_status.configure(foreground="#0F766E")
            self.btn_recheck.configure(state=self._tk.DISABLED)
        else:
            self.btn_recheck.configure(state=self._tk.NORMAL)

    def apply_git_status(self, git_status: Mapping[str, Any]) -> None:
        if self.is_closed or self.app.is_closing:
            return
        self.last_git_status = dict(git_status)
        if git_status.get("status") != "not_probed":
            self._status_mode = "result"
            self.btn_recheck.configure(state=self._tk.NORMAL)
        self._render_git_status()

    def _render_git_status(self) -> None:
        if self.is_closed:
            return
        t = self.app._t
        st = self.last_git_status
        enabled = self._status_mode == "result" and _current_user_git_dir(st) is not None
        self.btn_user_path.configure(state=self._tk.NORMAL if enabled else self._tk.DISABLED)
        if self._status_mode == "probing" or st is None or st.get("status") == "not_probed":
            self.var_git_status.set(t("git.guidance.status_probing"))
            self.lbl_git_status.configure(foreground="#0F766E")
            return
        if st.get("available") is True:
            self.var_git_status.set(
                t(
                    "git.guidance.status_detected",
                    mode=st.get("selection_mode") or "auto",
                    path=st.get("git_exe") or "",
                    status=st.get("git_version") or "verified",
                )
            )
            self.lbl_git_status.configure(foreground="#047857")
            return

        cat = str(st.get("category") or st.get("status") or "missing")
        src = str(st.get("override_source") or "BRIDGE_GIT_EXE")
        cfg_over = str(st.get("configured_override") or "-")
        detail = str(st.get("detail") or st.get("reason") or cat)
        mingit_exe = str(st.get("mingit_target_exe") or self.app.backend.expected_per_user_mingit_dir())

        if cat == "override_missing":
            msg = t("git.guidance.status_override_missing", source=src, path=cfg_over)
            color = "#B91C1C"
        elif cat == "override_reparse":
            msg = t("git.guidance.status_override_reparse", source=src, path=cfg_over)
            color = "#B91C1C"
        elif cat in {"override_invalid", "override_unlaunchable", "override_timeout"}:
            msg = t("git.guidance.status_override_invalid", source=src, path=cfg_over, error=detail)
            color = "#B91C1C"
        elif cat == "timeout":
            msg = t("git.guidance.status_timeout", error=detail)
            color = "#B91C1C"
        elif cat == "unlaunchable":
            msg = t("git.guidance.status_unlaunchable", path=cfg_over if cfg_over != "-" else mingit_exe, error=detail)
            color = "#B91C1C"
        else:
            msg = t("git.guidance.status_missing", path=mingit_exe)
            color = "#B45309"

        self.var_git_status.set(msg)
        self.lbl_git_status.configure(foreground=color)

    def _render_browser_feedback(self) -> None:
        if self.is_closed:
            return
        res = self.last_browser_result
        if res is None:
            self.var_browser_status.set("")
            if self._browser_lbl_packed:
                self.lbl_browser_status.pack_forget()
                self._browser_lbl_packed = False
            return
        if res.get("ok"):
            self.var_browser_status.set(
                self.app._t(
                    "git.guidance.browser_opened",
                    url=res.get("url") or _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
                )
            )
            self.lbl_browser_status.configure(foreground="#0F766E")
        else:
            self.var_browser_status.set(
                self.app._t(
                    "git.guidance.browser_failed",
                    error=res.get("error") or "browser_open_failed",
                    download_page_url=res.get("url") or _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
                )
            )
            self.lbl_browser_status.configure(foreground="#B91C1C")
        if not self._browser_lbl_packed:
            self.lbl_browser_status.pack(side=self._tk.TOP, anchor="w", pady=(4, 0))
            self._browser_lbl_packed = True

    def reapply_texts(self) -> None:
        if self.is_closed or self.app.is_closing:
            return
        t = self.app._t
        self.window.title(t("git.guidance.window_title"))
        self.lbl_header.configure(text=t("git.guidance.header"))
        self.lbl_lang.configure(text=t("git.guidance.language_label"))
        self._refresh_language_selector()
        self.when_box.configure(text=t("git.guidance.when_needed_title"))
        self.lbl_when_body.configure(text=t("git.guidance.when_needed_body"))
        self.status_box.configure(text=t("git.guidance.status_box_title"))
        self.inst_box.configure(text=t("git.guidance.instructions_box_title"))
        self._write_instructions()
        self.btn_open_download.configure(text=t("git.guidance.btn_open_download"))
        self.btn_recheck.configure(text=t("git.guidance.btn_recheck"))
        self.btn_user_path.configure(text=t("git.guidance.btn_user_path"))
        self.btn_close.configure(text=t("git.guidance.btn_close"))
        self._render_git_status()
        self._render_browser_feedback()

    def action_user_path(self):
        from tkinter import messagebox
        if self.is_closed or self.app.is_closing or self._status_mode != "result":
            return
        target = _current_user_git_dir(self.last_git_status)
        if target is None:
            return
        t = self.app._t
        title = t("git.guidance.btn_user_path")
        if not messagebox.askyesno(title, t("git.guidance.confirm_path", path=str(target)),
                                   default=messagebox.NO, parent=self.window):
            return
        if self.is_closed or self.app.is_closing:
            return
        try:
            import winreg
            fresh = self.app.backend.probe_git_status(force_verify=True)
            if _current_user_git_dir(fresh) != target:
                raise ValueError("Git verification changed")
            changed = _append_git_cmd(winreg, target)
        except (OSError, ValueError, _orca_projects.ProjectOperationError):
            messagebox.showerror(title, t("git.guidance.path_error"), parent=self.window)
            return
        _notify_user_environment()
        key = "git.guidance.path_added" if changed else "git.guidance.path_present"
        messagebox.showinfo(title, t(key) + "\n\n" + t("git.guidance.path_restart"), parent=self.window)
        return changed

    def action_open_download_page(self) -> dict[str, Any]:
        if self.is_closed or self.app.is_closing:
            return {"ok": False, "status": "closed", "url": _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL}
        res = self.app._ui_open_official_git_page()
        if not self.is_closed and not self.app.is_closing:
            self.last_browser_result = dict(res)
            self._render_browser_feedback()
        return res

    def action_recheck(self) -> dict[str, Any] | None:
        if self.is_closed or self.app.is_closing:
            return None
        return self.app.recheck_git_guidance(refresh_projects=True)

    def close(self) -> None:
        self.app.close_git_guidance()


class AgentBridgeTrayApp:
    """Windows system tray status & settings application sharing the existing Agent Bridge backend."""

    ORDER_FILTER_CODES: tuple[str, ...] = ("all", "active", "completed", "failed_or_unknown", "attention")

    def __init__(
        self,
        backend: TrayStatusBackend,
        *,
        start_minimized: bool = False,
        no_activate: bool = False,
        refresh_interval_ms: int = 3000,
        shell_notify_fn: Callable[[int, Any], bool] | None = None,
        guided_orca_setup: bool = False,
        labels: Mapping[str, str] | None = None,
        language: str | None = None,
        clipboard_fn: Callable[[str], None] | None = None,
        open_url_fn: Callable[[str], Any] | None = None,
        browse_orca_fn: Callable[[], str] | None = None,
        async_orca_retry: bool = True,
        async_git_probe: bool = True,
        defer_initial_orca_probe: bool = False,
    ):
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self._ttk = ttk
        self.backend = backend
        self.start_minimized = bool(start_minimized)
        self.no_activate = bool(no_activate)
        self.guided_orca_setup = bool(guided_orca_setup)
        self._custom_labels = labels is not None
        self._explicit_language_override = language
        self._clipboard_fn = clipboard_fn
        self._open_url_fn = open_url_fn
        self._browse_orca_fn = browse_orca_fn
        self._async_orca_retry = bool(async_orca_retry)
        self._async_git_probe = bool(async_git_probe)
        self._defer_initial_orca_probe = bool(defer_initial_orca_probe)
        self.refresh_interval_ms = max(250, int(refresh_interval_ms))

        resolved = self.backend.resolve_paths()
        lang_info = (
            _user_config.resolve_ui_language(language, windows_languages=self.backend.windows_languages)
            if language is not None
            else resolved["ui_language"]
        )
        self.ui_language_info: dict[str, Any] = dict(lang_info)
        self.ui_language_setting: str = str(lang_info["configured"])
        self.ui_language: str = str(lang_info["effective"])
        self.labels: Mapping[str, str] = (
            labels if labels is not None else _user_config.get_ui_catalog(self.ui_language)
        )

        # Withdraw BEFORE any widget construction or geometry update so Tk never flashes or steals focus!
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(self._t("tray.window_title"))
        self.root.geometry("1040x800")
        self.root.minsize(860, 620)

        self.is_minimized_to_tray: bool = False
        self.window_surface_mode: str = "withdrawn_init"
        self._in_window_transition: bool = False
        self.is_closing: bool = False
        self.last_snapshot: dict[str, Any] | None = None
        self.focus_stolen_events: int = 0
        self.focus_takeover_details: list[dict[str, Any]] = []
        self.activation_parked_events: int = 0
        self.activation_vetoed_events: list[dict[str, Any]] = []
        self.toplevel_hwnd: int = 0
        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agentbridge-tray-probe")
        self._refresh_future: Future | None = None
        self._pending_refresh_orca: bool = False
        self._snapshot_epoch: int = 0
        self._refresh_future_epoch: int = 0
        self._orca_retry_future: Future | None = None
        self._orca_retry_epoch: int = 0
        self._orca_retry_future_epoch: int = 0
        self._orca_cancel_state: dict[str, Any] = {"closing": False, "epoch": 0}
        self.git_guidance_window: GitGuidanceWindow | None = None
        self._git_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agentbridge-git-probe")
        self._git_probe_future: Future | None = None
        self._git_probe_epoch: int = 0
        self._git_probe_future_epoch: int = 0
        self._git_probe_future_fp: tuple[Any, ...] | None = None
        self._git_probe_future_refresh_projects: bool = False
        self._git_cancel_state: dict[str, Any] = {"closing": False, "epoch": 0}
        self._last_git_status: dict[str, Any] | None = None
        self._pump_after_id: str | None = None
        self._refresh_after_id: str | None = None
        self._orders_by_id: dict[str, dict[str, Any]] = {}
        self._projects_by_id: dict[str, dict[str, Any]] = {}
        self._banner_is_error: bool = False
        self._last_banner_key: str | None = None
        self._last_banner_kwargs: dict[str, Any] = {}
        self._order_filter_code: str = "all"
        self._filter_display_to_code: dict[str, str] = {}
        self._lang_display_to_code: dict[str, str] = {}

        tag, _ = Win32TrayController.window_title_for_state_dir(resolved["state_root"])
        self.tray = Win32TrayController(
            instance_tag=tag,
            on_action=lambda act: self._ui_queue.put(("tray_action", act)),
            get_menu_state=self._tray_menu_state,
            shell_notify_fn=shell_notify_fn,
        )

        self._configure_styles()
        self._build_widgets()

        # Intercept close (X) -> hide into system tray when registered, or minimize to Windows taskbar!
        # Note: Do NOT bind `<Unmap>` / `<Map>` Python callbacks on `self.root`: `ctypes.WinDLL` releases
        # the GIL during `ShowWindow`/`SetWindowPos` without setting `_tkinter`'s `tcl_tstate`, which aborts
        # CPython 3.14 (`PyEval_RestoreThread`) if Tk's `WndProc` synchronously invokes a Python binding.
        # External titlebar/taskbar minimize & restore transitions are synced safely in `_process_pending_once()`.
        self.root.protocol("WM_DELETE_WINDOW", self.minimize_to_tray)

        # Background launches (`--start-minimized` / `--no-activate`) must never issue an activation request:
        # Tk's first wrapper creation in `update_idletasks()` activates the still-withdrawn wrapper, which takes
        # the foreground from the user's app/game whenever this process holds a foreground-activation right.
        initial_guard = (
            self._nonactivating_guard() if (self.start_minimized or self.no_activate) else nullcontext()
        )
        with initial_guard:
            self.root.update_idletasks()
            self.toplevel_hwnd = _resolve_toplevel_hwnd(self.root)
            self._apply_taskbar_accessible_exstyle(self.toplevel_hwnd)

            self.tray.start(tooltip=self._t("tray.tooltip_starting"), badge="offline")
            if self.start_minimized or self.no_activate:
                self._park_local_activation()

            # Initial snapshot populates local config/SQLite immediately; live CLI launches defer subprocess/HTTP probes off the UI thread.
            if self._defer_initial_orca_probe:
                initial_snap = self.backend.collect_snapshot(
                    refresh_orca=False,
                    probe_http=False,
                    skip_external_probes=True,
                )
            else:
                initial_snap = self.backend.collect_snapshot(refresh_orca=True, probe_http=True)
            self._apply_snapshot(initial_snap)

            if self.start_minimized:
                self.minimize_to_tray()
            else:
                self.restore_from_tray(activate=not self.no_activate)

        if self.guided_orca_setup and not self.start_minimized and not self.no_activate:
            self.root.after(150, self.open_guided_orca_dialog)

        self._schedule_loops()
        if self._defer_initial_orca_probe:
            self.request_refresh(refresh_orca=True)

    def _t(self, key: str, **kwargs: Any) -> str:
        return _user_config.ui_label(key, catalog=self.labels, **kwargs)

    def _tray_menu_state(self) -> dict[str, Any]:
        deliv = (self.last_snapshot or {}).get("delivery") or {}
        return {
            "minimized": self.is_minimized_to_tray,
            "delivery_enabled": bool(deliv.get("delivery_enabled")),
            "delivery_env_locked": bool(deliv.get("env_override_active")),
            "menu_labels": {
                "open": self._t("tray.menu_open"),
                "minimize": self._t("tray.menu_minimize"),
                "refresh": self._t("tray.menu_refresh"),
                "delivery_pinned": self._t("tray.menu_delivery_pinned"),
                "delivery_disable": self._t("tray.menu_delivery_disable"),
                "delivery_enable": self._t("tray.menu_delivery_enable"),
                "exit": self._t("tray.menu_exit"),
            },
        }

    def _language_option_items(self) -> list[tuple[str, str]]:
        detected_code = str(self.ui_language_info.get("windows_detected") or _user_config.DEFAULT_UI_LANGUAGE)
        detected_name = _user_config.UI_LANGUAGE_DISPLAY_NAMES.get(detected_code, detected_code)
        auto_label = self._t("tray.settings.lang_auto_option", detected=detected_name)
        items: list[tuple[str, str]] = [("auto", auto_label)]
        for code in _user_config.SUPPORTED_UI_LANGUAGES:
            items.append((code, _user_config.UI_LANGUAGE_DISPLAY_NAMES[code]))
        return items

    def _refresh_language_selector(self) -> None:
        items = self._language_option_items()
        self._lang_display_to_code = {label: code for code, label in items}
        labels_list = [label for _, label in items]
        self.cb_ui_language.configure(values=labels_list)
        selected_label = next(
            (label for code, label in items if code == self.ui_language_setting),
            labels_list[0],
        )
        self.var_ui_language.set(selected_label)

    def _refresh_order_filter_selector(self) -> None:
        items = [
            (code, self._t(f"tray.orders.filter_{code}"))
            for code in self.ORDER_FILTER_CODES
        ]
        self._filter_display_to_code = {label: code for code, label in items}
        labels_list = [label for _, label in items]
        self.cb_order_filter.configure(values=labels_list)
        selected_label = next(
            (label for code, label in items if code == self._order_filter_code),
            labels_list[0],
        )
        self.var_order_filter.set(selected_label)

    def _normalize_order_filter(self, raw: str) -> str:
        val = (raw or "").strip()
        if val in self.ORDER_FILTER_CODES:
            self._order_filter_code = val
            return val
        mapped = self._filter_display_to_code.get(val)
        if mapped in self.ORDER_FILTER_CODES:
            self._order_filter_code = mapped
            return mapped
        return self._order_filter_code

    def _apply_language_state(self, lang_info: Mapping[str, Any]) -> None:
        self.ui_language_info = dict(lang_info)
        self.ui_language_setting = str(lang_info.get("configured") or "auto")
        self.ui_language = str(lang_info.get("effective") or _user_config.DEFAULT_UI_LANGUAGE)
        if not self._custom_labels:
            self.labels = _user_config.get_ui_catalog(self.ui_language)

    def _reapply_all_widget_texts(self) -> None:
        self.root.title(self._t("tray.window_title"))
        self.lbl_header_title.configure(text=self._t("tray.header_title"))
        self.btn_git_help.configure(text=self._t("tray.btn_git_help"))
        self.btn_refresh.configure(text=self._t("tray.btn_refresh"))
        self.btn_minimize.configure(
            text=self._t("tray.btn_minimize_tray" if self.tray.shell_notify_registered else "tray.btn_minimize_taskbar")
        )
        self.btn_exit.configure(text=self._t("tray.btn_exit"))

        self.orca_recovery_box.configure(text=self._t("orca.recovery.box_title"))
        self.btn_recovery_init.configure(text=self._t("orca.recovery.btn_init_config"))
        self.btn_recovery_guided.configure(text=self._t("orca.recovery.btn_guided_setup"))
        self.btn_recovery_download.configure(text=self._t("orca.setup.btn_open_download_page"))
        self.btn_recovery_retry.configure(text=self._t("orca.setup.btn_retry_discovery"))
        self.btn_recovery_browse.configure(text=self._t("orca.setup.btn_browse_manual"))

        self.notebook.tab(self.tab_orders, text=self._t("tray.tab_orders"))
        self.notebook.tab(self.tab_projects, text=self._t("tray.tab_projects"))
        self.notebook.tab(self.tab_settings, text=self._t("tray.tab_settings"))

        # Orders tab static texts
        self.lbl_order_filter.configure(text=self._t("tray.orders.filter_label"))
        self._refresh_order_filter_selector()
        order_col_keys = {
            "job_id": "tray.orders.col_job_id",
            "status": "tray.orders.col_status",
            "project": "tray.orders.col_project",
            "workspace": "tray.orders.col_workspace",
            "routing": "tray.orders.col_routing",
            "agent": "tray.orders.col_agent",
            "delivery": "tray.orders.col_delivery",
            "mammouth": "tray.orders.col_mammouth",
        }
        for cid, key in order_col_keys.items():
            self.tree_orders.heading(cid, text=self._t(key))
        self.detail_frame.configure(text=self._t("tray.orders.detail_box_title"))

        # Projects tab static texts
        self.base_box.configure(text=self._t("tray.projects.base_box_title"))
        self.lbl_base_path.configure(text=self._t("tray.projects.base_path_label"))
        self.chk_create_base.configure(text=self._t("tray.projects.create_if_missing"))
        self.btn_save_base.configure(text=self._t("tray.projects.btn_save_base"))
        self.def_box.configure(text=self._t("tray.projects.default_box_title"))
        self.list_box.configure(text=self._t("tray.projects.list_box_title"))
        proj_col_keys = {
            "display_name": "tray.projects.col_name",
            "kind": "tray.projects.col_kind",
            "availability": "tray.projects.col_availability",
            "default": "tray.projects.col_default",
            "project_id": "tray.projects.col_project_id",
            "workspace_id": "tray.projects.col_workspace_id",
            "path": "tray.projects.col_path",
        }
        for cid, key in proj_col_keys.items():
            self.tree_projects.heading(cid, text=self._t(key))
        self.btn_set_default_proj.configure(text=self._t("tray.projects.btn_set_default"))
        self.lbl_adopt_path.configure(text=self._t("tray.projects.adopt_label"))
        self.btn_adopt_proj.configure(text=self._t("tray.projects.btn_adopt"))
        self.lbl_new_git_name.configure(text=self._t("tray.projects.new_git_label"))
        self.btn_create_proj.configure(text=self._t("tray.projects.btn_create_base"))
        self.btn_projects_git_help.configure(text=self._t("tray.btn_git_help"))
        self.lbl_relocate_path.configure(text=self._t("tray.projects.relocate_label"))
        self.btn_relocate_proj.configure(text=self._t("tray.projects.btn_relocate"))

        # Settings tab static texts
        self.lang_box.configure(text=self._t("tray.settings.lang_box_title"))
        self.lbl_ui_language.configure(text=self._t("tray.settings.lang_label"))
        self.lbl_ui_language_hint.configure(text=self._t("tray.settings.lang_hint"))
        self._refresh_language_selector()
        self.deliv_box.configure(text=self._t("tray.settings.delivery_box_title"))
        self.chk_delivery.configure(text=self._t("tray.settings.delivery_checkbox"))
        self.btn_save_delivery.configure(text=self._t("tray.settings.btn_save_delivery"))
        self.lbl_delivery_connector.configure(text=self._t("tray.settings.connector_label"))
        self.lbl_delivery_chats_prompt.configure(text=self._t("tray.settings.chats_prompt"))
        self.orca_box.configure(text=self._t("tray.settings.orca_box_title"))
        self.lbl_orca_manual.configure(text=self._t("tray.settings.orca_manual_label"))
        self.btn_orca_browse.configure(text=self._t("orca.setup.btn_browse_manual"))
        self.btn_orca_use_manual.configure(text=self._t("orca.setup.btn_use_manual"))
        self.btn_orca_auto.configure(text=self._t("tray.settings.btn_orca_auto"))
        self.btn_orca_guided.configure(text=self._t("orca.recovery.btn_guided_setup"))
        self.btn_settings_git_help.configure(text=self._t("tray.btn_git_help"))
        self.diag_box.configure(text=self._t("tray.settings.diag_box_title"))
        self.btn_copy_mcp_url.configure(text=self._t("mcp.auth.btn_copy_url"))
        self.btn_copy_bearer.configure(text=self._t("mcp.auth.btn_copy_token"))
        if self.git_guidance_window is not None and not self.git_guidance_window.is_closed:
            self.git_guidance_window.reapply_texts()

        if self._last_banner_key is not None:
            self._set_banner_key(
                self._last_banner_key,
                is_error=self._banner_is_error,
                **self._last_banner_kwargs,
            )

    def _configure_styles(self) -> None:
        style = self._ttk.Style(self.root)
        with suppress(Exception):
            if "vista" in style.theme_names():
                style.theme_use("vista")
        style.configure("Header.TFrame", padding=10)
        style.configure("Title.TLabel", font=("Segoe UI", 12, "bold"))
        style.configure("Sub.TLabel", font=("Segoe UI", 9))
        style.configure("BadgeReady.TLabel", foreground="#047857", font=("Segoe UI", 9, "bold"))
        style.configure("BadgeWarn.TLabel", foreground="#B45309", font=("Segoe UI", 9, "bold"))
        style.configure("BadgeMuted.TLabel", foreground="#475569", font=("Segoe UI", 9, "bold"))

    def _build_widgets(self) -> None:
        tk = self._tk
        ttk = self._ttk

        # --- Top Persistent Summary Bar ---
        header = ttk.Frame(self.root, style="Header.TFrame")
        header.pack(side=tk.TOP, fill=tk.X)

        top_row = ttk.Frame(header)
        top_row.pack(side=tk.TOP, fill=tk.X)
        self.lbl_header_title = ttk.Label(top_row, text=self._t("tray.header_title"), style="Title.TLabel")
        self.lbl_header_title.pack(side=tk.LEFT)

        btn_bar = ttk.Frame(top_row)
        btn_bar.pack(side=tk.RIGHT)
        self.btn_git_help = ttk.Button(
            btn_bar, text=self._t("tray.btn_git_help"), command=self.open_git_guidance
        )
        self.btn_git_help.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_refresh = ttk.Button(
            btn_bar, text=self._t("tray.btn_refresh"), command=lambda: self.request_refresh(refresh_orca=True)
        )
        self.btn_refresh.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_minimize = ttk.Button(
            btn_bar, text=self._t("tray.btn_minimize_tray"), command=self.minimize_to_tray
        )
        self.btn_minimize.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_exit = ttk.Button(btn_bar, text=self._t("tray.btn_exit"), command=self.exit_app)
        self.btn_exit.pack(side=tk.LEFT)

        self.var_summary_service = tk.StringVar(value=self._t("tray.summary_service_checking"))
        self.var_summary_workspace = tk.StringVar(value=self._t("tray.summary_workspace_checking"))
        self.var_summary_delivery = tk.StringVar(value=self._t("tray.summary_delivery_checking"))
        self.var_status_banner = tk.StringVar(value="")

        meta_grid = ttk.Frame(header)
        meta_grid.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        self.lbl_service = ttk.Label(meta_grid, textvariable=self.var_summary_service, style="BadgeMuted.TLabel")
        self.lbl_service.grid(row=0, column=0, sticky="w", padx=(0, 18))
        ttk.Label(meta_grid, textvariable=self.var_summary_delivery, style="Sub.TLabel").grid(
            row=0, column=1, sticky="w", padx=(0, 18)
        )
        ttk.Label(
            meta_grid, textvariable=self.var_summary_workspace, style="Sub.TLabel", wraplength=900, justify=tk.LEFT
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self.lbl_banner = ttk.Label(
            header, textvariable=self.var_status_banner, foreground="#0F766E", wraplength=900, justify=tk.LEFT
        )
        self.lbl_banner.pack(side=tk.TOP, anchor="w", pady=(4, 0))

        # --- Inline Non-Intrusive Orca Onboarding & Disappearance Recovery Bar (Shown Only When Needed) ---
        self.orca_recovery_box = ttk.LabelFrame(
            header,
            text=self._t("orca.recovery.box_title"),
            padding=8,
        )
        self.var_orca_recovery_msg = tk.StringVar(value="")
        ttk.Label(
            self.orca_recovery_box,
            textvariable=self.var_orca_recovery_msg,
            wraplength=900,
            justify=tk.LEFT,
            foreground="#B45309",
        ).pack(side=tk.TOP, anchor="w")
        rec_btns = ttk.Frame(self.orca_recovery_box)
        rec_btns.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        self.btn_recovery_init = ttk.Button(
            rec_btns,
            text=self._t("orca.recovery.btn_init_config"),
            command=self._ui_initialize_user_config,
        )
        self.btn_recovery_guided = ttk.Button(
            rec_btns,
            text=self._t("orca.recovery.btn_guided_setup"),
            command=self.open_guided_orca_dialog,
        )
        self.btn_recovery_guided.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_recovery_download = ttk.Button(
            rec_btns,
            text=self._t("orca.setup.btn_open_download_page"),
            command=self._ui_open_official_orca_page,
        )
        self.btn_recovery_download.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_recovery_retry = ttk.Button(
            rec_btns,
            text=self._t("orca.setup.btn_retry_discovery"),
            command=self._ui_retry_orca_discovery,
        )
        self.btn_recovery_retry.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_recovery_browse = ttk.Button(
            rec_btns,
            text=self._t("orca.setup.btn_browse_manual"),
            command=self._ui_browse_orca_manual,
        )
        self.btn_recovery_browse.pack(side=tk.LEFT)
        self._recovery_box_visible = False

        # --- Notebook Tabs ---
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        self.tab_orders = ttk.Frame(self.notebook, padding=8)
        self.tab_projects = ttk.Frame(self.notebook, padding=8)
        self.tab_settings = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.tab_orders, text=self._t("tray.tab_orders"))
        self.notebook.add(self.tab_projects, text=self._t("tray.tab_projects"))
        self.notebook.add(self.tab_settings, text=self._t("tray.tab_settings"))

        self._build_orders_tab()
        self._build_projects_tab()
        self._build_settings_tab()

    def _build_orders_tab(self) -> None:
        tk = self._tk
        ttk = self._ttk

        filter_bar = ttk.Frame(self.tab_orders)
        filter_bar.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        self.var_orders_counts = tk.StringVar(value=self._t("tray.orders.counts_initial"))
        ttk.Label(
            filter_bar,
            textvariable=self.var_orders_counts,
            font=("Segoe UI", 9, "bold"),
            wraplength=640,
            justify=tk.LEFT,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        filter_right = ttk.Frame(filter_bar)
        filter_right.pack(side=tk.RIGHT, anchor="ne")
        self.lbl_order_filter = ttk.Label(filter_right, text=self._t("tray.orders.filter_label"))
        self.lbl_order_filter.pack(side=tk.LEFT, padx=(8, 4))
        self.var_order_filter = tk.StringVar(value="all")
        self.cb_order_filter = ttk.Combobox(
            filter_right,
            textvariable=self.var_order_filter,
            state="readonly",
            width=22,
        )
        self.cb_order_filter.pack(side=tk.LEFT)
        self.cb_order_filter.bind("<<ComboboxSelected>>", lambda _e: self._populate_orders_tree())
        self._refresh_order_filter_selector()

        paned = ttk.PanedWindow(self.tab_orders, orient=tk.VERTICAL)
        paned.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        tree_frame = ttk.Frame(paned)
        cols = ("job_id", "status", "project", "workspace", "routing", "agent", "delivery", "mammouth")
        self.tree_orders = ttk.Treeview(tree_frame, columns=cols, show="headings", height=6, selectmode="browse")
        headings = {
            "job_id": (self._t("tray.orders.col_job_id"), 90),
            "status": (self._t("tray.orders.col_status"), 100),
            "project": (self._t("tray.orders.col_project"), 110),
            "workspace": (self._t("tray.orders.col_workspace"), 175),
            "routing": (self._t("tray.orders.col_routing"), 95),
            "agent": (self._t("tray.orders.col_agent"), 120),
            "delivery": (self._t("tray.orders.col_delivery"), 95),
            "mammouth": (self._t("tray.orders.col_mammouth"), 105),
        }
        for cid, (title, width) in headings.items():
            self.tree_orders.heading(cid, text=title)
            self.tree_orders.column(cid, width=width, anchor="w")
        yscroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree_orders.yview)
        self.tree_orders.configure(yscrollcommand=yscroll.set)
        self.tree_orders.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_orders.bind("<<TreeviewSelect>>", self._on_order_selected)
        paned.add(tree_frame, weight=3)

        self.detail_frame = ttk.LabelFrame(paned, text=self._t("tray.orders.detail_box_title"), padding=6)
        self.txt_order_detail = tk.Text(self.detail_frame, height=6, wrap=tk.WORD, font=("Consolas", 9))
        dscroll = ttk.Scrollbar(self.detail_frame, orient=tk.VERTICAL, command=self.txt_order_detail.yview)
        self.txt_order_detail.configure(yscrollcommand=dscroll.set, state=tk.DISABLED)
        self.txt_order_detail.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dscroll.pack(side=tk.RIGHT, fill=tk.Y)
        paned.add(self.detail_frame, weight=2)

    def _build_projects_tab(self) -> None:
        tk = self._tk
        ttk = self._ttk

        self.base_box = ttk.LabelFrame(self.tab_projects, text=self._t("tray.projects.base_box_title"), padding=8)
        self.base_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 8))
        self.var_projects_base = tk.StringVar(value="")
        self.var_create_base_if_missing = tk.BooleanVar(value=True)
        self.var_base_status = tk.StringVar(value=self._t("tray.projects.base_status_checking"))

        row_b = ttk.Frame(self.base_box)
        row_b.pack(side=tk.TOP, fill=tk.X)
        self.lbl_base_path = ttk.Label(row_b, text=self._t("tray.projects.base_path_label"))
        self.lbl_base_path.pack(side=tk.LEFT)
        ttk.Entry(row_b, textvariable=self.var_projects_base).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.chk_create_base = ttk.Checkbutton(
            row_b, text=self._t("tray.projects.create_if_missing"), variable=self.var_create_base_if_missing
        )
        self.chk_create_base.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_save_base = ttk.Button(
            row_b, text=self._t("tray.projects.btn_save_base"), command=self._ui_save_projects_base
        )
        self.btn_save_base.pack(side=tk.LEFT)
        ttk.Label(
            self.base_box, textvariable=self.var_base_status, style="Sub.TLabel", wraplength=900, justify=tk.LEFT
        ).pack(side=tk.TOP, anchor="w", pady=(4, 0))

        self.def_box = ttk.LabelFrame(self.tab_projects, text=self._t("tray.projects.default_box_title"), padding=8)
        self.def_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 8))
        self.var_default_project_detail = tk.StringVar(value=self._t("tray.avail.unselected"))
        ttk.Label(
            self.def_box, textvariable=self.var_default_project_detail, wraplength=900, justify=tk.LEFT
        ).pack(side=tk.TOP, anchor="w")

        self.list_box = ttk.LabelFrame(self.tab_projects, text=self._t("tray.projects.list_box_title"), padding=8)
        self.list_box.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        pcols = ("display_name", "kind", "availability", "default", "project_id", "workspace_id", "path")
        tree_wrap = ttk.Frame(self.list_box)
        tree_wrap.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.tree_projects = ttk.Treeview(tree_wrap, columns=pcols, show="headings", height=5, selectmode="browse")
        pheads = {
            "display_name": (self._t("tray.projects.col_name"), 125),
            "kind": (self._t("tray.projects.col_kind"), 55),
            "availability": (self._t("tray.projects.col_availability"), 95),
            "default": (self._t("tray.projects.col_default"), 90),
            "project_id": (self._t("tray.projects.col_project_id"), 135),
            "workspace_id": (self._t("tray.projects.col_workspace_id"), 155),
            "path": (self._t("tray.projects.col_path"), 225),
        }
        for cid, (title, width) in pheads.items():
            self.tree_projects.heading(cid, text=title)
            self.tree_projects.column(cid, width=width, anchor="w")
        pyscroll = ttk.Scrollbar(tree_wrap, orient=tk.VERTICAL, command=self.tree_projects.yview)
        self.tree_projects.configure(yscrollcommand=pyscroll.set)
        self.tree_projects.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        pyscroll.pack(side=tk.RIGHT, fill=tk.Y)

        # Split actions cleanly across 3 rows so long Spanish/CJK labels never overflow horizontally
        action_bar1 = ttk.Frame(self.list_box)
        action_bar1.pack(side=tk.TOP, fill=tk.X, pady=(8, 0))
        self.btn_set_default_proj = ttk.Button(
            action_bar1,
            text=self._t("tray.projects.btn_set_default"),
            command=self._ui_set_selected_default_project,
        )
        self.btn_set_default_proj.pack(side=tk.LEFT, padx=(0, 12))
        self.lbl_adopt_path = ttk.Label(action_bar1, text=self._t("tray.projects.adopt_label"))
        self.lbl_adopt_path.pack(side=tk.LEFT)
        self.var_adopt_path = tk.StringVar(value="")
        ttk.Entry(action_bar1, textvariable=self.var_adopt_path).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=6
        )
        self.btn_adopt_proj = ttk.Button(
            action_bar1, text=self._t("tray.projects.btn_adopt"), command=self._ui_adopt_project
        )
        self.btn_adopt_proj.pack(side=tk.LEFT)

        action_bar2 = ttk.Frame(self.list_box)
        action_bar2.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        self.lbl_new_git_name = ttk.Label(action_bar2, text=self._t("tray.projects.new_git_label"))
        self.lbl_new_git_name.pack(side=tk.LEFT)
        self.var_new_project_name = tk.StringVar(value="")
        ttk.Entry(action_bar2, textvariable=self.var_new_project_name, width=28).pack(side=tk.LEFT, padx=6)
        self.btn_create_proj = ttk.Button(
            action_bar2, text=self._t("tray.projects.btn_create_base"), command=self._ui_create_project
        )
        self.btn_create_proj.pack(side=tk.LEFT)
        self.btn_projects_git_help = ttk.Button(
            action_bar2, text=self._t("tray.btn_git_help"), command=self.open_git_guidance
        )
        self.btn_projects_git_help.pack(side=tk.LEFT, padx=(6, 0))

        reloc_bar = ttk.Frame(self.list_box)
        reloc_bar.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        self.lbl_relocate_path = ttk.Label(reloc_bar, text=self._t("tray.projects.relocate_label"))
        self.lbl_relocate_path.pack(side=tk.LEFT)
        self.var_relocate_path = tk.StringVar(value="")
        ttk.Entry(reloc_bar, textvariable=self.var_relocate_path).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=6
        )
        self.btn_relocate_proj = ttk.Button(
            reloc_bar, text=self._t("tray.projects.btn_relocate"), command=self._ui_relocate_project
        )
        self.btn_relocate_proj.pack(side=tk.LEFT)

    def _build_settings_tab(self) -> None:
        tk = self._tk
        ttk = self._ttk

        # --- Single Per-User Display Language Option ---
        self.lang_box = ttk.LabelFrame(
            self.tab_settings,
            text=self._t("tray.settings.lang_box_title"),
            padding=6,
        )
        self.lang_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        lrow = ttk.Frame(self.lang_box)
        lrow.pack(side=tk.TOP, fill=tk.X)
        self.lbl_ui_language = ttk.Label(lrow, text=self._t("tray.settings.lang_label"))
        self.lbl_ui_language.pack(side=tk.LEFT)
        self.var_ui_language = tk.StringVar(value="")
        self.cb_ui_language = ttk.Combobox(
            lrow,
            textvariable=self.var_ui_language,
            state="readonly",
            width=36,
        )
        self.cb_ui_language.pack(side=tk.LEFT, padx=(6, 0))
        self.cb_ui_language.bind("<<ComboboxSelected>>", self._on_ui_language_selected)
        self._refresh_language_selector()
        self.lbl_ui_language_hint = ttk.Label(
            self.lang_box,
            text=self._t("tray.settings.lang_hint"),
            style="Sub.TLabel",
            wraplength=900,
            justify=tk.LEFT,
        )
        self.lbl_ui_language_hint.pack(side=tk.TOP, anchor="w", pady=(4, 0))

        # --- Mammouth Origin-Chat Automatic Delivery Switch ---
        self.deliv_box = ttk.LabelFrame(
            self.tab_settings,
            text=self._t("tray.settings.delivery_box_title"),
            padding=6,
        )
        self.deliv_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))

        self.var_delivery_enabled = tk.BooleanVar(value=False)
        self.var_delivery_connector = tk.StringVar(value=_user_config.DEFAULT_MAMMOUTH_CONNECTOR)
        self.var_delivery_readiness = tk.StringVar(value="")

        dtop = ttk.Frame(self.deliv_box)
        dtop.pack(side=tk.TOP, fill=tk.X)
        self.chk_delivery = ttk.Checkbutton(
            dtop,
            text=self._t("tray.settings.delivery_checkbox"),
            variable=self.var_delivery_enabled,
        )
        self.chk_delivery.pack(side=tk.LEFT)

        dconn = ttk.Frame(self.deliv_box)
        dconn.pack(side=tk.TOP, fill=tk.X, pady=(6, 4))
        self.lbl_delivery_connector = ttk.Label(dconn, text=self._t("tray.settings.connector_label"))
        self.lbl_delivery_connector.pack(side=tk.LEFT)
        ttk.Entry(dconn, textvariable=self.var_delivery_connector, width=26).pack(side=tk.LEFT, padx=6)
        ttk.Label(dconn, textvariable=self.var_delivery_readiness, style="Sub.TLabel").pack(side=tk.LEFT, padx=8)
        self.btn_save_delivery = ttk.Button(
            dconn, text=self._t("tray.settings.btn_save_delivery"), command=self._ui_save_delivery
        )
        self.btn_save_delivery.pack(side=tk.RIGHT)

        self.lbl_delivery_chats_prompt = ttk.Label(
            self.deliv_box,
            text=self._t("tray.settings.chats_prompt"),
            style="Sub.TLabel",
            wraplength=900,
            justify=tk.LEFT,
        )
        self.lbl_delivery_chats_prompt.pack(side=tk.TOP, anchor="w")
        self.txt_delivery_chats = tk.Text(self.deliv_box, height=2, wrap=tk.NONE, font=("Consolas", 9))
        self.txt_delivery_chats.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))

        # --- Orca CLI & Per-User Runtime Configuration (2 rows so entry stays spacious in all 4 languages) ---
        self.orca_box = ttk.LabelFrame(self.tab_settings, text=self._t("tray.settings.orca_box_title"), padding=6)
        self.orca_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 6))
        orow1 = ttk.Frame(self.orca_box)
        orow1.pack(side=tk.TOP, fill=tk.X)
        self.lbl_orca_manual = ttk.Label(orow1, text=self._t("tray.settings.orca_manual_label"))
        self.lbl_orca_manual.pack(side=tk.LEFT)
        self.var_orca_manual_path = tk.StringVar(value="")
        ttk.Entry(orow1, textvariable=self.var_orca_manual_path).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.btn_orca_browse = ttk.Button(
            orow1,
            text=self._t("orca.setup.btn_browse_manual"),
            command=self._ui_browse_orca_manual,
        )
        self.btn_orca_browse.pack(side=tk.LEFT)

        orow2 = ttk.Frame(self.orca_box)
        orow2.pack(side=tk.TOP, fill=tk.X, pady=(6, 0))
        self.btn_orca_use_manual = ttk.Button(
            orow2, text=self._t("orca.setup.btn_use_manual"), command=self._ui_save_orca_manual
        )
        self.btn_orca_use_manual.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_orca_auto = ttk.Button(
            orow2, text=self._t("tray.settings.btn_orca_auto"), command=self._ui_save_orca_auto
        )
        self.btn_orca_auto.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_orca_guided = ttk.Button(
            orow2,
            text=self._t("orca.recovery.btn_guided_setup"),
            command=self.open_guided_orca_dialog,
        )
        self.btn_orca_guided.pack(side=tk.LEFT)
        self.btn_settings_git_help = ttk.Button(
            orow2,
            text=self._t("tray.btn_git_help"),
            command=self.open_git_guidance,
        )
        self.btn_settings_git_help.pack(side=tk.LEFT, padx=(6, 0))

        # --- Shared Auth & Diagnostics ---
        self.diag_box = ttk.LabelFrame(
            self.tab_settings,
            text=self._t("tray.settings.diag_box_title"),
            padding=6,
        )
        self.diag_box.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        auth_bar = ttk.Frame(self.diag_box)
        auth_bar.pack(side=tk.TOP, fill=tk.X, pady=(0, 4))
        self.btn_copy_mcp_url = ttk.Button(
            auth_bar,
            text=self._t("mcp.auth.btn_copy_url"),
            command=self._ui_copy_mcp_url,
        )
        self.btn_copy_mcp_url.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_copy_bearer = ttk.Button(
            auth_bar,
            text=self._t("mcp.auth.btn_copy_token"),
            command=self._ui_copy_bearer_token,
        )
        self.btn_copy_bearer.pack(side=tk.LEFT)
        self.txt_diagnostics = tk.Text(self.diag_box, height=3, wrap=tk.WORD, font=("Consolas", 9))
        self.txt_diagnostics.configure(state=tk.DISABLED)
        self.txt_diagnostics.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

    # --- UI Status Rendering (Zero Focus Changes!) ---

    def _set_banner(self, message: str, *, is_error: bool = False) -> None:
        self._last_banner_key = None
        self._last_banner_kwargs = {}
        self._banner_is_error = bool(is_error)
        self.var_status_banner.set(message)
        self.lbl_banner.configure(foreground="#B91C1C" if is_error else "#0F766E")

    def _set_banner_key(self, key: str, *, is_error: bool = False, **kwargs: Any) -> None:
        self._last_banner_key = key
        self._last_banner_kwargs = dict(kwargs)
        self._banner_is_error = bool(is_error)
        self.var_status_banner.set(self._t(key, **kwargs))
        self.lbl_banner.configure(foreground="#B91C1C" if is_error else "#0F766E")

    def _localize_availability(self, avail: str | None) -> str:
        key_map = {
            "available": "tray.avail.available",
            "disappeared": "tray.avail.disappeared",
            "unselected": "tray.avail.unselected",
            "tool_unavailable": "tray.avail.tool_unavailable",
        }
        k = key_map.get(str(avail or ""))
        return self._t(k) if k else str(avail or "")

    def _localize_base_status(self, status: str | None) -> str:
        key_map = {
            "ready": "tray.base_status.ready",
            "missing": "tray.base_status.missing",
            "not_configured": "tray.base_status.not_configured",
        }
        k = key_map.get(str(status or ""))
        return self._t(k) if k else str(status or "")

    def _localize_workspace_source(self, source: str | None) -> str:
        key_map = {
            "user_default": "tray.source.user_default",
            "legacy_env_workspace": "tray.source.legacy_env_workspace",
        }
        k = key_map.get(str(source or ""))
        return self._t(k) if k else str(source or "")

    def _localize_order_status(self, order: Mapping[str, Any]) -> str:
        if order.get("legacy_workspace_status") == "ambiguous_hold":
            return self._t("tray.status.queued_hold")
        if (order.get("worker_state") or {}).get("interactive_login_required"):
            return self._t("tray.status.running_login")
        st = str(order.get("status") or "")
        key_map = {
            "queued": "tray.status.queued",
            "running": "tray.status.running",
            "completed": "tray.status.completed",
            "failed": "tray.status.failed",
            "unknown": "tray.status.unknown",
        }
        k = key_map.get(st)
        return self._t(k) if k else st

    def _localize_chosen_workspace_label(self, order: Mapping[str, Any]) -> str:
        raw = str(order.get("chosen_workspace") or "")
        if raw == "(ambiguous hold — confirm project)":
            return self._t("tray.workspace.ambiguous_hold")
        if raw == "(legacy)":
            return self._t("tray.workspace.legacy")
        return raw

    def _apply_snapshot(self, snap: dict[str, Any], *, preserve_editors: bool = False) -> None:
        if self.is_closing:
            return
        fg_before = get_foreground_hwnd()
        self._snapshot_epoch += 1
        self.last_snapshot = snap

        if self._explicit_language_override is None and not self._custom_labels and isinstance(snap.get("ui_language"), Mapping):
            snap_lang = snap["ui_language"]
            if (
                str(snap_lang.get("effective")) != self.ui_language
                or str(snap_lang.get("configured")) != self.ui_language_setting
            ):
                self._apply_language_state(snap_lang)
                self._reapply_all_widget_texts()

        b = snap["backend"]
        srv_state = (
            self._t(
                "tray.summary_service_running",
                mcp_url=b["mcp_url"],
                lease_state=self._t("tray.lease_held" if b["server_lease_held"] else "tray.lease_free"),
            )
            if b["running"]
            else self._t("tray.summary_service_idle", mcp_url=b["mcp_url"])
        )
        self.var_summary_service.set(srv_state)
        self.lbl_service.configure(style="BadgeReady.TLabel" if b["running"] else "BadgeMuted.TLabel")

        cw = snap["projects"]["chosen_workspace"]
        if cw["source"] == "unselected":
            ws_text = self._t("tray.summary_workspace_unselected")
        else:
            ws_text = self._t(
                "tray.summary_workspace_selected",
                display_name=cw["display_name"],
                availability=self._localize_availability(cw["availability"]),
                path=cw["path"],
                source=self._localize_workspace_source(cw["source"]),
            )
        self.var_summary_workspace.set(ws_text)

        deliv = snap["delivery"]
        deliv_txt = (
            self._t(
                "tray.summary_delivery_on",
                count=len(deliv.get("chats") or ()),
                connector=deliv.get("connector") or "",
            )
            if deliv.get("delivery_enabled")
            else self._t("tray.summary_delivery_off")
        )
        if deliv.get("env_override_active"):
            deliv_txt += self._t("tray.summary_delivery_pinned_suffix")
        self.var_summary_delivery.set(deliv_txt)

        # Orders tab
        c = snap["orders"]["counts"]
        conv_count = len(snap["orders"].get("conversation_defaults") or [])
        self.var_orders_counts.set(
            self._t(
                "tray.orders.counts_summary",
                total=c["total"],
                running=c["running"],
                queued=c["queued"],
                completed=c["completed"],
                failed=c["failed"],
                unknown=c["unknown"],
                ambiguous_hold=c["ambiguous_hold"],
                waiting_login=c["waiting_for_agent_login"],
                conv_count=conv_count,
            )
        )
        self._populate_orders_tree()

        # Projects tab
        pinfo = snap["projects"]
        if not preserve_editors:
            self.var_projects_base.set(pinfo.get("projects_base") or "")
        self.var_base_status.set(
            self._t(
                "tray.projects.base_status_line",
                status=self._localize_base_status(pinfo.get("projects_base_status")),
                config_path=snap["paths"]["projects_config_path"],
            )
        )
        if cw["source"] == "unselected":
            self.var_default_project_detail.set(self._t("tray.projects.default_unselected"))
        else:
            detail_lines = [
                self._t(
                    "tray.projects.default_detail_line1",
                    name=cw["display_name"],
                    kind=cw.get("kind") or "legacy",
                    availability=self._localize_availability(cw["availability"]),
                ),
                self._t(
                    "tray.projects.default_detail_line2",
                    project_id=cw.get("project_id") or "-",
                    workspace_id=cw.get("workspace_id") or "-",
                ),
                self._t("tray.projects.default_detail_line3", path=cw.get("path") or "-"),
            ]
            if cw.get("availability") == "tool_unavailable":
                git_guidance = _user_config.format_git_tool_unavailable_guidance(
                    display_name=cw.get("display_name"),
                    path=cw.get("path"),
                    unavailable_reason=cw.get("unavailable_reason"),
                    catalog=self.labels,
                )
                detail_lines.append(
                    self._t("tray.projects.default_tool_unavailable", prompt=git_guidance)
                )
            elif cw.get("relocation_prompt"):
                detail_lines.append(
                    self._t("tray.projects.default_relocation", prompt=cw["relocation_prompt"])
                )
            self.var_default_project_detail.set("\n".join(detail_lines))

        prev_proj_sel = self.tree_projects.selection()
        selected_pid = prev_proj_sel[0] if prev_proj_sel else None
        self.tree_projects.delete(*self.tree_projects.get_children())
        self._projects_by_id.clear()
        for idx, proj in enumerate(pinfo.get("registered_projects") or []):
            iid = str(proj.get("project_id") or proj.get("repo_id") or f"proj_{idx}")
            self._projects_by_id[iid] = proj
            self.tree_projects.insert(
                "",
                self._tk.END,
                iid=iid,
                values=(
                    proj.get("display_name") or "",
                    proj.get("kind") or "",
                    self._localize_availability(proj.get("availability")),
                    self._t("tray.projects.default_yes") if proj.get("is_configured_default") else "",
                    proj.get("project_id") or "",
                    proj.get("workspace_id") or "",
                    proj.get("path") or "",
                ),
            )
        if selected_pid and selected_pid in self._projects_by_id:
            self.tree_projects.selection_set(selected_pid)

        # Delivery & Settings tab
        rready = deliv.get("runtime_readiness") or {}
        self.var_delivery_readiness.set(
            self._t(
                "tray.settings.readiness_line",
                modules=self._t(
                    "tray.settings.readiness_ok" if rready.get("modules_ready") else "tray.settings.readiness_missing"
                ),
                playwright=self._t(
                    "tray.settings.readiness_installed"
                    if rready.get("playwright_installed")
                    else "tray.settings.readiness_not_installed"
                ),
            )
        )
        if not preserve_editors:
            self.var_delivery_enabled.set(bool(deliv.get("delivery_enabled")))
            self.var_delivery_connector.set(deliv.get("connector") or _user_config.DEFAULT_MAMMOUTH_CONNECTOR)
            self.txt_delivery_chats.delete("1.0", self._tk.END)
            if deliv.get("chats"):
                self.txt_delivery_chats.insert("1.0", "\n".join(deliv["chats"]))
            self.var_orca_manual_path.set(snap["orca"].get("effective_path") or "")

        # Inline Orca onboarding & disappearance recovery bar (passive, zero popup / zero focus theft)
        orca_info = snap["orca"]
        paths_info = snap["paths"]
        cfg_err = paths_info.get("user_config_error")
        needs_cfg_init = bool(
            cfg_err
            or (
                not paths_info.get("user_config_loaded")
                and paths_info.get("user_config_path")
                and not snap["orders"].get("db_exists")
            )
        )
        orca_missing = orca_info.get("effective_path") is None
        rt_info = orca_info.get("runtime") if isinstance(orca_info.get("runtime"), Mapping) else {}
        rt_cat = _user_config.infer_orca_readiness_category(rt_info)
        orca_rt_unready = (not orca_missing) and (rt_cat not in ("ready", "not_probed"))
        dl_url = (orca_info.get("official_source") or {}).get(
            "download_page_url", _user_config.OFFICIAL_ORCA_DOWNLOAD_PAGE_URL
        )
        if cfg_err or needs_cfg_init or orca_missing or orca_rt_unready:
            if cfg_err:
                rec_msg = self._t("orca.recovery.banner_config_error", error=cfg_err)
            elif orca_missing and orca_info.get("path_status") == "disappeared":
                rec_msg = self._t(
                    "orca.recovery.banner_disappeared",
                    path=orca_info.get("configured_path") or "",
                    url=dl_url,
                )
            elif orca_missing:
                rec_msg = self._t("orca.recovery.banner_missing", url=dl_url)
            elif needs_cfg_init:
                rec_msg = self._t("orca.recovery.banner_uninitialized")
            else:
                rec_key, _, rec_kwargs = _user_config.orca_readiness_ui_key_and_kwargs(
                    path=orca_info.get("effective_path"),
                    runtime_diag=rt_info,
                    mode=orca_info.get("selection_mode") or "auto",
                    context="recovery_banner",
                )
                rec_msg = self._t(rec_key, **rec_kwargs)
            self.var_orca_recovery_msg.set(rec_msg)
            if needs_cfg_init:
                if not self.btn_recovery_init.winfo_ismapped():
                    self.btn_recovery_init.pack(side=self._tk.LEFT, padx=(0, 6), before=self.btn_recovery_guided)
            else:
                self.btn_recovery_init.pack_forget()
            if not self._recovery_box_visible:
                self.orca_recovery_box.pack(side=self._tk.TOP, fill=self._tk.X, pady=(6, 0))
                self._recovery_box_visible = True
        elif self._recovery_box_visible:
            self.orca_recovery_box.pack_forget()
            self._recovery_box_visible = False

        # Compute localized tooltip matching the active UI language (respecting 127-char Win32 limit)
        ws_short = cw["display_name"] or self._t("tray.tooltip_ws_unselected")
        srv_short = self._t("tray.tooltip_srv_running" if b["running"] else "tray.tooltip_srv_idle")
        active_tooltip = self._t(
            "tray.tooltip_format",
            server_status=srv_short,
            running=c["running"],
            queued=c["queued"],
            completed=c["completed"],
            workspace=ws_short,
        )[:127]
        snap["tooltip"] = active_tooltip

        # Update system tray icon badge & tooltip silently before diagnostics rendering,
        # and rescue any withdrawn window immediately if tray registration was lost.
        tray_ok = self.tray.update(tooltip=active_tooltip, badge=snap["badge"])
        with suppress(Exception):
            self.btn_minimize.configure(
                text=self._t("tray.btn_minimize_tray" if tray_ok else "tray.btn_minimize_taskbar")
            )
        if self.is_minimized_to_tray and not tray_ok:
            self._fallback_minimize_without_tray(reason=self._t("tray.banner.fallback_restored"))

        diag_lines = [
            self._t(
                "tray.settings.diag_platform",
                platform=snap["platform"]["platform"],
                python_version=snap["platform"]["python_version"],
                tk_version=snap["platform"]["tk_version"],
            ),
            self._t(
                "tray.settings.diag_desktop",
                window_station=snap["platform"]["window_station"],
                desktop_name=snap["platform"]["desktop_name"],
                shell_tray_present=snap["platform"]["shell_tray_present"],
                tray_registered=self.tray.shell_notify_registered,
                surface=self.window_surface_mode,
            ),
            self._t(
                "tray.settings.diag_language",
                effective=self.ui_language,
                configured=self.ui_language_setting,
                source=self.ui_language_info.get("source"),
            ),
            self._t(
                "tray.settings.diag_user_config",
                path=snap["paths"]["user_config_path"] or self._t("tray.settings.diag_unconfigured"),
            ),
            self._t(
                "tray.settings.diag_state_dir",
                state_dir=snap["paths"]["state_dir"],
                external=snap["paths"]["external_state"],
            ),
            self._t(
                "tray.settings.diag_dpapi",
                status=snap["credential"].get("status"),
                valid=snap["credential"].get("valid_for_current_user"),
            ),
            self._t(
                "tray.settings.diag_orca",
                mode=snap["orca"]["selection_mode"],
                path=snap["orca"]["effective_path"] or self._t("tray.settings.diag_not_found"),
                runtime_status=(snap["orca"]["runtime"] or {}).get("status"),
            ),
        ]
        git_snap = snap.get("git") if isinstance(snap.get("git"), Mapping) else None
        if isinstance(git_snap, Mapping):
            diag_lines.append(
                self._t(
                    "tray.settings.diag_git",
                    mode=git_snap.get("selection_mode") or "auto",
                    path=git_snap.get("git_exe") or self._t("tray.settings.diag_not_found"),
                    status=git_snap.get("git_version") or git_snap.get("status") or "not_probed",
                )
            )
            if git_snap.get("status") != "not_probed":
                self._last_git_status = dict(git_snap)
                if (
                    self.git_guidance_window is not None
                    and not self.git_guidance_window.is_closed
                    and (self._git_probe_future is None or self._git_probe_future.done())
                ):
                    self.git_guidance_window.apply_git_status(git_snap)
        if snap.get("issues"):
            diag_lines.append("")
            diag_lines.append(self._t("tray.settings.diag_issues_header"))
            for iss in snap["issues"]:
                iss_code = str(iss.get("code") or "")
                iss_msg = iss.get("message")
                iss_act = iss.get("action")
                if iss_code.startswith("orca_runtime_") and orca_info.get("effective_path"):
                    loc_key, _, loc_kw = _user_config.orca_readiness_ui_key_and_kwargs(
                        path=orca_info.get("effective_path"),
                        runtime_diag=rt_info,
                        mode=orca_info.get("selection_mode") or "auto",
                        context="recovery_banner",
                    )
                    iss_msg = self._t(loc_key, **loc_kw)
                    iss_act = None
                elif iss_code in ("default_project_git_unavailable", "registered_project_git_unavailable"):
                    iss_msg = _user_config.format_git_tool_unavailable_guidance(
                        display_name=iss.get("display_name") or cw.get("display_name"),
                        path=iss.get("path") or cw.get("path"),
                        unavailable_reason=iss.get("unavailable_reason") or cw.get("unavailable_reason"),
                        catalog=self.labels,
                    )
                    iss_act = None
                diag_lines.append(f"  - [{iss.get('severity', 'info').upper()}] {iss_code}: {iss_msg}")
                if iss_act:
                    diag_lines.append(f"    {self._t('tray.settings.diag_action_prefix', action=iss_act)}")
        else:
            diag_lines.append("")
            diag_lines.append(self._t("tray.settings.diag_no_issues"))

        self._write_readonly_text(self.txt_diagnostics, "\n".join(diag_lines))

        self._record_unexpected_focus_change(fg_before)

    def _populate_orders_tree(self) -> None:
        snap = self.last_snapshot
        if not snap:
            return
        flt = self._normalize_order_filter(self.var_order_filter.get())
        prev_sel = self.tree_orders.selection()
        selected_jid = prev_sel[0] if prev_sel else None

        self.tree_orders.delete(*self.tree_orders.get_children())
        self._orders_by_id.clear()
        for order in snap["orders"].get("orders") or []:
            st = order["status"]
            attn = bool(
                order.get("legacy_workspace_status") == "ambiguous_hold"
                or (order.get("worker_state") or {}).get("interactive_login_required")
                or order.get("needs_relocation")
            )
            if flt == "active" and st not in ("queued", "running"):
                continue
            if flt == "completed" and st != "completed":
                continue
            if flt == "failed_or_unknown" and st not in ("failed", "unknown"):
                continue
            if flt == "attention" and not attn:
                continue

            jid = order["job_id"]
            self._orders_by_id[jid] = order
            status_label = self._localize_order_status(order)
            agent_label = order["agent"] + (f" ({order['model']})" if order.get("model") else "")
            self.tree_orders.insert(
                "",
                self._tk.END,
                iid=jid,
                values=(
                    jid[:12] + "...",
                    status_label,
                    order["project_display"],
                    self._localize_chosen_workspace_label(order),
                    order.get("routing_source") or "-",
                    agent_label,
                    order["delivery_mode"],
                    order["mammouth_delivery_status"],
                ),
            )

        if selected_jid and selected_jid in self._orders_by_id:
            self.tree_orders.selection_set(selected_jid)
            self._render_order_detail(self._orders_by_id[selected_jid])
        elif self._orders_by_id:
            first_jid = next(iter(self._orders_by_id))
            self.tree_orders.selection_set(first_jid)
            self._render_order_detail(self._orders_by_id[first_jid])
        else:
            conv_defs = snap["orders"].get("conversation_defaults") or []
            msg = self._t("tray.orders.empty_message")
            if conv_defs:
                msg += "\n\n" + self._t("tray.orders.conv_bindings_header") + "\n" + "\n".join(
                    f"  - {c['conversation_id']}: {c['display_name']} ({c['path'] or c['workspace_id']})"
                    for c in conv_defs
                )
            self._write_readonly_text(self.txt_order_detail, msg)

    def _on_order_selected(self, _event=None) -> None:
        sel = self.tree_orders.selection()
        if not sel:
            return
        order = self._orders_by_id.get(sel[0])
        if order:
            self._render_order_detail(order)

    def _render_order_detail(self, order: dict[str, Any]) -> None:
        target = order.get("target") or {}
        default_val = self._t("tray.orders.detail_default_value")
        lines = [
            self._t(
                "tray.orders.detail_line_job",
                job_id=order["job_id"],
                status=order["status"],
                request_key=order["request_key"],
            ),
            self._t(
                "tray.orders.detail_line_project",
                project_display=order["project_display"],
                caller=order["project"],
                routing_source=order.get("routing_source") or "-",
            ),
            self._t(
                "tray.orders.detail_line_workspace",
                workspace=self._localize_chosen_workspace_label(order),
            ),
            self._t(
                "tray.orders.detail_line_orca_ids",
                project_id=target.get("project_id") or "-",
                repo_id=target.get("repo_id") or "-",
                workspace_id=target.get("workspace_id") or "-",
                selector=target.get("workspace_selector") or "-",
            ),
            self._t(
                "tray.orders.detail_line_agent",
                agent=order["agent"],
                model=order.get("model") or default_val,
                effort=order.get("effort") or default_val,
            ),
            self._t(
                "tray.orders.detail_line_delivery",
                delivery_mode=order["delivery_mode"],
                mammouth_status=order["mammouth_delivery_status"],
            ),
        ]
        if order.get("conversation_id"):
            lines.append(
                self._t("tray.orders.detail_line_conversation", conversation_id=order["conversation_id"])
            )
        if order.get("dispatch_id") or order.get("run_id"):
            lines.append(
                self._t(
                    "tray.orders.detail_line_run",
                    run_id=order.get("run_id") or "-",
                    task_id=order.get("task_id") or "-",
                    dispatch_id=order.get("dispatch_id") or "-",
                )
            )
        if order.get("continuation"):
            cont = order["continuation"]
            cont_line = self._t(
                "tray.orders.detail_line_continuation",
                count=cont["attempt_count"],
                latest_state=cont.get("latest_state"),
            )
            if cont.get("followup_dispatch_id"):
                cont_line += self._t(
                    "tray.orders.detail_line_continuation_followup",
                    followup_dispatch_id=cont["followup_dispatch_id"],
                )
            lines.append(cont_line)
        if order.get("action"):
            lines.append(self._t("tray.orders.detail_line_action", action=order["action"]))
        lines.append("-" * 78)
        if order.get("report"):
            lines.append(self._t("tray.orders.detail_report_header"))
            lines.append(order["report"])
        else:
            lines.append(self._t("tray.orders.detail_prompt_preview", preview=order.get("body_preview") or ""))
        self._write_readonly_text(self.txt_order_detail, "\n".join(lines))

    def _write_readonly_text(self, widget, content: str) -> None:
        widget.configure(state=self._tk.NORMAL)
        widget.delete("1.0", self._tk.END)
        widget.insert("1.0", content)
        widget.configure(state=self._tk.DISABLED)

    # --- Settings Actions (Delegating Directly to Backend Modules) ---

    def _on_ui_language_selected(self, _event=None) -> None:
        chosen_label = self.var_ui_language.get()
        code = self._lang_display_to_code.get(chosen_label)
        if code:
            self._ui_save_language(code)

    def _ui_save_language(self, language_setting: str) -> dict[str, Any] | None:
        try:
            res = self.backend.save_ui_language(language_setting)
            self._explicit_language_override = None
            self._custom_labels = False
            self._apply_language_state(res["resolved_language"])
            self._reapply_all_widget_texts()
            display_name = (
                _user_config.UI_LANGUAGE_DISPLAY_NAMES[self.ui_language]  # type: ignore[index]
                if self.ui_language_setting != "auto"
                else self._t(
                    "tray.settings.lang_auto_option",
                    detected=_user_config.UI_LANGUAGE_DISPLAY_NAMES.get(
                        self.ui_language, self.ui_language
                    ),
                )
            )
            self._set_banner_key("tray.banner.lang_saved", is_error=False, display_name=display_name)
            self._apply_snapshot(
                self.backend.collect_snapshot(
                    refresh_orca=False,
                    probe_http=False,
                    skip_external_probes=True,
                ),
                preserve_editors=True,
            )
            return res
        except Exception as error:
            self._set_banner_key("tray.banner.lang_error", is_error=True, error=error)
            return None

    def _ui_save_projects_base(self) -> None:
        raw = self.var_projects_base.get().strip() or None
        try:
            res = self.backend.save_projects_base(
                raw,
                create_if_missing=bool(self.var_create_base_if_missing.get()),
            )
            self._set_banner_key(
                "tray.banner.projects_base_saved",
                is_error=False,
                projects_base=res["projects_base"],
                created=res["created"],
            )
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.projects_base_error", is_error=True, error=error)

    def _ui_set_selected_default_project(self) -> None:
        sel = self.tree_projects.selection()
        if not sel:
            self._set_banner_key("tray.banner.select_project_first", is_error=True)
            return
        proj = self._projects_by_id.get(sel[0]) or {}
        selector = proj.get("project_id") or proj.get("repo_id") or sel[0]
        try:
            res = self.backend.save_default_project(str(selector))
            dp = res["default_project"]
            self._set_banner_key(
                "tray.banner.default_project_saved",
                is_error=False,
                display_name=dp["display_name"],
                path=dp["path"],
            )
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.default_project_error", is_error=True, error=error)

    def _ui_adopt_project(self) -> None:
        raw = self.var_adopt_path.get().strip()
        if not raw:
            self._set_banner_key("tray.banner.adopt_path_required", is_error=True)
            return
        try:
            res = self.backend.adopt_project(raw, expected_kind="auto", select_as_default=False)
            p = res["project"]
            self._set_banner_key(
                "tray.banner.adopt_saved",
                is_error=False,
                display_name=p["display_name"],
                kind=p["kind"],
                path=p["path"],
            )
            self.var_adopt_path.set("")
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.adopt_error", is_error=True, error=error)

    def _ui_create_project(self) -> None:
        name = self.var_new_project_name.get().strip()
        if not name:
            self._set_banner_key("tray.banner.create_name_required", is_error=True)
            return
        try:
            res = self.backend.create_project(name, select_as_default=False)
            p = res["project"]
            self._set_banner_key(
                "tray.banner.create_saved",
                is_error=False,
                display_name=p["display_name"],
                path=p["path"],
            )
            self.var_new_project_name.set("")
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.create_error", is_error=True, error=error)

    def _ui_relocate_project(self) -> None:
        sel = self.tree_projects.selection()
        new_p = self.var_relocate_path.get().strip()
        if not sel or not new_p:
            self._set_banner_key("tray.banner.relocate_required", is_error=True)
            return
        proj = self._projects_by_id.get(sel[0]) or {}
        selector = proj.get("project_id") or proj.get("repo_id") or sel[0]
        try:
            res = self.backend.relocate_project(str(selector), new_p)
            ad = res["adopted"]
            self._set_banner_key(
                "tray.banner.relocate_saved",
                is_error=False,
                display_name=ad["display_name"],
                path=ad["path"],
            )
            self.var_relocate_path.set("")
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.relocate_error", is_error=True, error=error)

    def _ui_save_delivery(self) -> None:
        enabled = bool(self.var_delivery_enabled.get())
        connector = self.var_delivery_connector.get().strip() or _user_config.DEFAULT_MAMMOUTH_CONNECTOR
        raw_lines = [
            ln.strip()
            for ln in self.txt_delivery_chats.get("1.0", self._tk.END).splitlines()
            if ln.strip()
        ]
        chats_arg = raw_lines if (raw_lines or enabled) else None
        try:
            res = self.backend.save_mammouth_delivery(
                enabled=enabled,
                chats=chats_arg,
                connector=connector if chats_arg is not None else None,
            )
            state_str = self._t(
                "tray.banner.delivery_state_enabled"
                if res["delivery_enabled"]
                else "tray.banner.delivery_state_disabled"
            )
            self._set_banner_key("tray.banner.delivery_saved", is_error=False, state=state_str)
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=False, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.delivery_error", is_error=True, error=error)

    def _ui_save_orca_manual(self) -> None:
        if self.is_closing:
            return
        self._orca_retry_epoch += 1
        raw = self.var_orca_manual_path.get().strip()
        if not raw:
            self._set_banner_key("tray.banner.orca_path_required", is_error=True)
            return
        try:
            res = self.backend.save_orca_selection(manual_path=raw)
            snap = self.backend.collect_snapshot(refresh_orca=True, probe_http=False)
            rt_diag = (snap.get("orca") or {}).get("runtime") or {}
            rt_cat = _user_config.infer_orca_readiness_category(rt_diag)
            if rt_cat in ("ready", "not_probed"):
                self._set_banner_key("tray.banner.orca_manual_saved", is_error=False, path=res["orca_exe"])
            else:
                b_key, b_err, b_kw = _user_config.orca_readiness_ui_key_and_kwargs(
                    path=res["orca_exe"],
                    runtime_diag=rt_diag,
                    mode="manual",
                    context="manual",
                )
                self._set_banner_key(b_key, is_error=b_err, **b_kw)
            self._apply_snapshot(snap)
        except Exception as error:
            self._set_banner_key("tray.banner.orca_path_error", is_error=True, error=error)

    def _ui_save_orca_auto(self) -> None:
        if self.is_closing:
            return
        self._orca_retry_epoch += 1
        try:
            res = self.backend.save_orca_selection(auto=True)
            self._set_banner_key(
                "tray.banner.orca_auto_saved",
                is_error=False,
                path=res["orca_exe"] or self._t("tray.banner.orca_auto_not_found"),
            )
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.orca_auto_error", is_error=True, error=error)

    def _ui_initialize_user_config(self) -> None:
        if self.is_closing:
            return
        self._orca_retry_epoch += 1
        try:
            cfg_p = self.backend.ensure_user_config_initialized(force_reinit=True)
            self._set_banner_key("tray.banner.init_config_saved", is_error=False, path=cfg_p)
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        except Exception as error:
            self._set_banner_key("tray.banner.init_config_error", is_error=True, error=error)

    def _finish_ui_orca_retry_result(self, res: Mapping[str, Any]) -> None:
        if self.is_closing:
            return
        if res.get("found"):
            b_key, b_err, b_kw = _user_config.orca_readiness_ui_key_and_kwargs(
                path=res.get("orca_exe"),
                runtime_diag=res.get("runtime") if isinstance(res.get("runtime"), Mapping) else None,
                mode=str(res.get("orca_selection_mode") or "auto"),
                context="retry",
            )
            self._set_banner_key(b_key, is_error=b_err, **b_kw)
        else:
            self._set_banner_key("orca.setup.status_still_missing", is_error=True)
        # `retry_orca_discovery` already committed the probed Orca runtime cache: refresh snapshot without a second `orca status`.
        self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=False, probe_http=False))

    def _ui_retry_orca_discovery(self, *, run_async: bool | None = None) -> dict[str, Any] | None:
        if self.is_closing:
            return None
        if self._orca_retry_future is not None and not self._orca_retry_future.done():
            return None
        use_async = self._async_orca_retry if run_async is None else bool(run_async)
        self._orca_retry_epoch += 1
        req_epoch = self._orca_retry_epoch
        self._orca_cancel_state["epoch"] = req_epoch
        if use_async:
            self._set_banner_key("orca.setup.status_probing", is_error=False)
            with suppress(Exception):
                self.btn_recovery_retry.configure(state=self._tk.DISABLED)
            self._orca_retry_future_epoch = req_epoch
            self._orca_retry_future = self._executor.submit(
                _run_background_orca_retry_task,
                self.backend,
                req_epoch=req_epoch,
                cancel_state=self._orca_cancel_state,
            )
            return None
        try:
            res = _run_background_orca_retry_task(
                self.backend,
                req_epoch=req_epoch,
                cancel_state=self._orca_cancel_state,
            )
            if not self.is_closing and req_epoch == self._orca_retry_epoch:
                self._finish_ui_orca_retry_result(res)
            return res
        except Exception as error:
            if not self.is_closing:
                self._set_banner_key("tray.banner.orca_retry_error", is_error=True, error=error)
            return None

    def _ui_browse_orca_manual(self) -> None:
        from tkinter import filedialog

        chosen = (
            self._browse_orca_fn()
            if self._browse_orca_fn is not None
            else filedialog.askopenfilename(
                parent=self.root,
                title=self._t("orca.setup.file_dialog_title"),
                filetypes=[
                    (self._t("orca.setup.file_filter_exe"), "orca.exe *.exe *.cmd *.bat"),
                    (self._t("orca.setup.file_filter_all"), "*.*"),
                ],
            )
        )
        if not chosen:
            return
        self.var_orca_manual_path.set(chosen)
        self._ui_save_orca_manual()

    def _ui_open_official_orca_page(self) -> None:
        res = self.backend.open_official_orca_download_page(
            consent=True,
            page="download",
            open_url_fn=self._open_url_fn,
        )
        if res.get("ok"):
            self._set_banner_key("orca.setup.status_browser_opened", is_error=False, url=res["url"])
        else:
            self._set_banner_key(
                "orca.setup.status_offline_failed",
                is_error=True,
                error=res.get("error") or "browser error",
                download_page_url=res.get("url") or _user_config.OFFICIAL_ORCA_DOWNLOAD_PAGE_URL,
            )

    def _ui_open_official_git_page(self) -> dict[str, Any]:
        res = self.backend.open_official_git_download_page(
            consent=True,
            open_url_fn=self._open_url_fn,
        )
        if res.get("ok"):
            self._set_banner_key("git.guidance.browser_opened", is_error=False, url=res["url"])
        else:
            self._set_banner_key(
                "git.guidance.browser_failed",
                is_error=True,
                error=res.get("error") or "browser_open_failed",
                download_page_url=res.get("url") or _user_config.OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
            )
        return res

    def _git_probe_context_fingerprint(self) -> tuple[Any, ...]:
        resolved = self.backend.resolve_paths()
        return (
            self.backend.git_executable,
            self.backend._extract_env_ci("BRIDGE_GIT_EXE"),
            self.backend._extract_env_ci("PATH"),
            self.backend._extract_env_ci("LOCALAPPDATA"),
            self.backend._extract_env_ci("ProgramFiles"),
            self.backend._extract_env_ci("ProgramFiles(x86)"),
            str(resolved["projects_config_path"]),
        )

    def invalidate_git_probe(self) -> int:
        """Invalidate any in-flight Git probe epoch so stale callbacks are dropped."""
        self._git_probe_epoch += 1
        self._git_cancel_state["epoch"] = self._git_probe_epoch
        self._git_probe_future = None
        if (
            not self.is_closing
            and self.git_guidance_window is not None
            and not self.git_guidance_window.is_closed
        ):
            self.git_guidance_window.set_probing_state(False)
        return self._git_probe_epoch

    def _finish_ui_git_probe_result(self, payload: Mapping[str, Any]) -> None:
        if self.is_closing:
            return
        git_res = payload.get("git")
        if not isinstance(git_res, Mapping):
            return
        self._last_git_status = dict(git_res)
        snap = payload.get("snapshot")
        if isinstance(snap, dict):
            snap_lang = (snap.get("ui_language") or {}).get("effective")
            if self._explicit_language_override is None and not self._custom_labels and snap_lang != self.ui_language:
                snap = self.backend.collect_snapshot(
                    refresh_orca=False,
                    probe_http=False,
                    skip_external_probes=True,
                    _preprobed_git=git_res,
                )
            self._apply_snapshot(snap, preserve_editors=not self.is_minimized_to_tray)
        if payload.get("refresh_projects"):
            if git_res.get("available") is True:
                self._set_banner_key(
                    "tray.banner.git_detected",
                    is_error=False,
                    path=git_res.get("git_exe") or "",
                    status=git_res.get("git_version") or "verified",
                )
            else:
                self._set_banner_key(
                    "tray.banner.git_still_unavailable",
                    is_error=True,
                    status=git_res.get("category") or git_res.get("reason") or "unavailable",
                )
        if self.git_guidance_window is not None and not self.git_guidance_window.is_closed:
            self.git_guidance_window.apply_git_status(git_res)

    def recheck_git_guidance(
        self,
        *,
        refresh_projects: bool = True,
        run_async: bool | None = None,
    ) -> dict[str, Any] | None:
        """Probe Git via `orca_projects.resolve_git_executable` without blocking Tk; deduplicates concurrent requests."""
        if self.is_closing:
            return None
        if self._git_probe_future is not None and not self._git_probe_future.done():
            return None

        use_async = self._async_git_probe if run_async is None else bool(run_async)
        self._git_probe_epoch += 1
        req_epoch = self._git_probe_epoch
        self._git_cancel_state["epoch"] = req_epoch
        req_fp = self._git_probe_context_fingerprint()

        last_snap = self.last_snapshot or {}
        projs = (last_snap.get("projects") or {}) if isinstance(last_snap.get("projects"), Mapping) else {}
        cw = projs.get("chosen_workspace") if isinstance(projs.get("chosen_workspace"), Mapping) else {}
        reg_list = projs.get("registered_projects") if isinstance(projs.get("registered_projects"), list) else []
        had_tool_unavailable = bool(
            cw.get("availability") == "tool_unavailable"
            or any(isinstance(p, Mapping) and p.get("availability") == "tool_unavailable" for p in reg_list)
        )
        prev_available = (
            bool(self._last_git_status["available"])
            if isinstance(self._last_git_status, Mapping) and isinstance(self._last_git_status.get("available"), bool)
            else None
        )

        if use_async:
            if self.git_guidance_window is not None and not self.git_guidance_window.is_closed:
                self.git_guidance_window.set_probing_state(True)
            self._git_probe_future_epoch = req_epoch
            self._git_probe_future_fp = req_fp
            self._git_probe_future_refresh_projects = bool(refresh_projects)
            self._git_probe_future = self._git_executor.submit(
                _run_background_git_probe_task,
                self.backend,
                req_epoch=req_epoch,
                cancel_state=self._git_cancel_state,
                refresh_projects=refresh_projects,
                had_tool_unavailable=had_tool_unavailable,
                prev_available=prev_available,
            )
            return None

        payload = _run_background_git_probe_task(
            self.backend,
            req_epoch=req_epoch,
            cancel_state=self._git_cancel_state,
            refresh_projects=refresh_projects,
            had_tool_unavailable=had_tool_unavailable,
            prev_available=prev_available,
        )
        if (
            not self.is_closing
            and req_epoch == self._git_probe_epoch
            and req_fp == self._git_probe_context_fingerprint()
            and not payload.get("cancelled")
        ):
            self._finish_ui_git_probe_result(payload)
        return payload.get("git") if isinstance(payload.get("git"), dict) else None

    def open_git_guidance(
        self,
        *,
        show: bool | None = None,
        activate: bool | None = None,
    ) -> GitGuidanceWindow | None:
        """Open or reuse the single nonmodal Git setup & recovery helper window (explicit user action only)."""
        if self.is_closing:
            return None
        fg_before = get_foreground_hwnd()
        should_show = (not self.is_minimized_to_tray) if show is None else bool(show)
        should_activate = bool(
            should_show
            and (not self.no_activate)
            and (True if activate is None else bool(activate))
        )
        guard = self._nonactivating_guard() if not should_activate else nullcontext()
        try:
            with guard:
                helper = self.git_guidance_window
                if helper is None or helper.is_closed:
                    helper = GitGuidanceWindow(self)
                    self.git_guidance_window = helper
                    if isinstance(self._last_git_status, Mapping) and self._last_git_status.get("status") != "not_probed":
                        helper.apply_git_status(self._last_git_status)

                if should_show:
                    if not should_activate and _WIN32 is not None:
                        helper.window.update_idletasks()
                        h_hwnd = _resolve_toplevel_hwnd(helper.window)
                        if h_hwnd:
                            self._map_window_nonactivating(h_hwnd)
                        else:
                            helper.window.deiconify()
                    else:
                        helper.window.deiconify()
                        with suppress(Exception):
                            helper.window.state("normal")
                        if should_activate:
                            with suppress(Exception):
                                helper.window.lift()
        finally:
            if not should_activate:
                self._record_unexpected_focus_change(fg_before)

        if self._git_probe_future is None or self._git_probe_future.done():
            self.recheck_git_guidance(refresh_projects=False)
        return self.git_guidance_window

    def close_git_guidance(self) -> None:
        """Close the nonmodal Git guidance helper cleanly and invalidate any in-flight probe callbacks."""
        self._git_probe_epoch += 1
        self._git_cancel_state["epoch"] = self._git_probe_epoch
        self._git_probe_future = None
        helper = self.git_guidance_window
        self.git_guidance_window = None
        if helper is not None and not helper.is_closed:
            helper.is_closed = True
            for attr_name in ("var_language", "var_git_status", "var_browser_status"):
                with suppress(Exception):
                    delattr(helper, attr_name)
            with suppress(Exception):
                helper.window.destroy()
            helper.app = None  # type: ignore[assignment]

    def _ui_copy_mcp_url(self) -> None:
        url = ((self.last_snapshot or {}).get("backend") or {}).get("mcp_url") or (
            f"http://127.0.0.1:{_user_config.DEFAULT_USER_PORT}/mcp"
        )
        try:
            setter = self._clipboard_fn if self._clipboard_fn is not None else _user_config.set_windows_clipboard_unicode
            setter(url)
            self._set_banner_key("mcp.auth.copied_url", is_error=False, url=url)
        except Exception as error:
            self._set_banner_key("tray.banner.copy_url_error", is_error=True, error=error)

    def _ui_copy_bearer_token(self) -> None:
        try:
            self.backend.copy_bearer_token_to_clipboard(clipboard_fn=self._clipboard_fn)
            self._set_banner_key("mcp.auth.copied_token", is_error=False)
        except Exception as error:
            self._set_banner_key("tray.banner.copy_token_error", is_error=True, error=error)

    def open_guided_orca_dialog(
        self,
        *,
        confirm_fn: Callable[[str, str], bool] | None = None,
        download_installer_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Open the consent-driven Guided Orca Setup dialog parented to `self.root` (only on explicit user action)."""
        if self.is_closing:
            return {"ok": False, "outcome": "canceled", "orca_found": False, "orca_exe": None}
        open_page_cb = (
            (lambda pg: self.backend.open_official_orca_download_page(consent=True, page=pg, open_url_fn=self._open_url_fn))
            if self._open_url_fn is not None
            else None
        )
        dlg = _user_config.OrcaOnboardingDialog(
            config_path=self.backend.user_config_path,
            program_root=self.backend.program_root,
            env=self.backend.env,
            registry_hints=self.backend.registry_hints,
            labels=self.labels if self._custom_labels else None,
            language=self.ui_language_setting if not self._custom_labels else None,
            windows_languages=self.backend.windows_languages,
            parent=self.root,
            on_change=self._on_guided_dialog_changed,
            confirm_fn=confirm_fn,
            browse_file_fn=self._browse_orca_fn,
            download_installer_fn=download_installer_fn,
            open_page_fn=open_page_cb,
            status_runner_fn=self.backend._status_runner_fn,
            monotonic_fn=self.backend._monotonic_fn,
            sleep_fn=self.backend._sleep_fn,
        )
        receipt = dlg.run()
        if self.is_closing:
            return receipt
        if dlg.config_path is not None and dlg.config_path.is_file():
            self.backend.user_config_path = dlg.config_path
            self.backend.startup_path_error = None
        self._explicit_language_override = None
        self._orca_retry_epoch += 1
        rt_from_dlg = receipt.get("runtime") if isinstance(receipt, Mapping) else None
        if isinstance(rt_from_dlg, Mapping) and rt_from_dlg.get("status") != "not_probed":
            self.backend.apply_probed_orca_runtime(rt_from_dlg, refresh_projects_if_ready=True)
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=False, probe_http=False))
        else:
            self.backend._invalidate_orca_cache()
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))
        return receipt

    def _on_guided_dialog_changed(self, res: Mapping[str, Any] | None = None) -> None:
        if self.is_closing:
            return
        self._explicit_language_override = None
        self._orca_retry_epoch += 1
        if isinstance(res, Mapping) and "ui_language" in res and "orca_exe" not in res:
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=False, probe_http=False))
            return
        rt_diag = res.get("runtime") if isinstance(res, Mapping) else None
        if isinstance(rt_diag, Mapping) and rt_diag.get("status") != "not_probed":
            self.backend.apply_probed_orca_runtime(rt_diag, refresh_projects_if_ready=True)
            self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=False, probe_http=False))
            return
        self.backend._invalidate_orca_cache()
        self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=True, probe_http=False))

    # --- Tray Minimize, Taskbar/Visible Fallback, Restore, Focus Non-Intrusion, & Clean Shutdown ---

    def _record_unexpected_focus_change(self, fg_before: int) -> None:
        """Count any Bridge-owned foreground takeover during a non-activating transition.

        External-to-external foreground changes (the user switching apps meanwhile) are not ours and are
        ignored; a change *to* any window owned by this process (Tk toplevel, tray window, helper) counts.
        """
        fg_after = get_foreground_hwnd()
        if fg_after and fg_after != fg_before and is_bridge_owned_hwnd(fg_after):
            self.focus_stolen_events += 1
            self.focus_takeover_details.append(
                {"before": fg_before, "after": fg_after, "toplevel": self.toplevel_hwnd}
            )

    def _record_tk_activation_block(self, fn: str, hwnd: int) -> None:
        self.activation_vetoed_events.append({"kind": f"tk:{fn}", "hwnd": hwnd, "toplevel": getattr(self, "toplevel_hwnd", 0)})
        del self.activation_vetoed_events[:-50]

    def _record_activation_veto(self, code: int, hwnd: int) -> None:
        self.activation_vetoed_events.append(
            {
                "kind": "activate" if code == HCBT_ACTIVATE else "focus",
                "hwnd": hwnd,
                "toplevel": getattr(self, "toplevel_hwnd", 0),
            }
        )
        del self.activation_vetoed_events[:-50]

    def _nonactivating_guard(self):
        """Scope a non-activating transition: veto any activation/focus request on this thread's windows.

        Skipped when a Bridge window already owns the foreground (the user is working in it), so user-driven
        minimize/restore keeps normal Windows activation semantics. The hidden tray sink stays allowed so
        `_park_local_activation()` keeps working inside the guard.
        """
        if _WIN32 is None or self.is_closing or is_bridge_owned_hwnd(get_foreground_hwnd()):
            return nullcontext()
        return self._nonactivating_guard_scope()

    @contextmanager
    def _nonactivating_guard_scope(self):
        sink = lambda: int(getattr(self.tray, "hwnd", 0) or 0)  # noqa: E731
        own_thread = int(_WIN32["kernel32"].GetCurrentThreadId())

        def _block(hwnd: int) -> bool:
            # Any window of this (Tk) thread except the hidden activation sink.
            return hwnd != sink() and int(_WIN32["user32"].GetWindowThreadProcessId(hwnd, None) or 0) == own_thread

        with intercept_tk_activation_calls(_block, on_block=self._record_tk_activation_block), veto_thread_activation(
            allow_hwnds=lambda: (sink(),), on_veto=self._record_activation_veto
        ):
            yield

    def _bridge_holds_local_activation(self) -> bool:
        hwnd = self.toplevel_hwnd
        if _WIN32 is None or not hwnd:
            return False
        active = get_thread_active_hwnd()
        focus = get_thread_focus_hwnd()
        if active == hwnd:
            return True
        return bool(focus) and (focus == hwnd or bool(_WIN32["user32"].IsChild(hwnd, focus)))

    def _park_local_activation(self) -> bool:
        """Drop the status window's queue-local activation/focus while another app owns the foreground.

        Tk's first wrapper creation (`UpdateWrapper`, run inside `update_idletasks()` while still withdrawn)
        calls `SetFocus(child)` + `SetActiveWindow(wrapper)`. In a background process that activation stays
        local, but the wrapper remains this queue's active window through `SW_SHOWMINNOACTIVE` /
        `SW_SHOWNOACTIVATE` transitions, and `WS_EX_NOACTIVATE` does not apply to an already-active window:
        whenever Windows promotes this queue to the foreground (e.g. restoring its active minimized window),
        the wrapper is what becomes foreground. Parking activation on the hidden, never-shown tray message
        window is thread-local only (no other process is activated or touched) and is skipped whenever a
        Bridge window already owns the foreground (the user is working in it).
        """
        if _WIN32 is None or self.is_closing:
            return False
        sink = int(getattr(self.tray, "hwnd", 0) or 0)
        if not sink or is_bridge_owned_hwnd(get_foreground_hwnd()):
            return False
        if not self._bridge_holds_local_activation():
            return False
        _WIN32["user32"].SetActiveWindow(sink)
        self.activation_parked_events += 1
        return True

    def _apply_taskbar_accessible_exstyle(self, hwnd: int, *, transient_noactivate: bool = False) -> None:
        """Ensure `hwnd` stays visible on the Windows taskbar (`WS_EX_APPWINDOW`, not `WS_EX_TOOLWINDOW`).

        `transient_noactivate=True` keeps `WS_EX_NOACTIVATE` set for the duration of a non-activating show
        transition even when `--no-activate` is off; callers re-apply the configured style afterwards so a
        user click can still activate the window and keyboard input keeps working.
        """
        if _WIN32 is None or not hwnd:
            return
        u = _WIN32["user32"]
        ex = _get_exstyle(hwnd)
        ex = (ex | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW
        if self.no_activate or transient_noactivate:
            ex |= WS_EX_NOACTIVATE
        else:
            ex &= ~WS_EX_NOACTIVATE
        _set_exstyle(hwnd, ex)
        u.SetWindowPos(
            hwnd,
            None,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

    def _map_window_nonactivating(self, hwnd: int) -> None:
        """Map or un-minimize `hwnd` without activating it and without promoting it to `HWND_TOP`.

        - Withdrawn (non-iconic) windows map directly at `HWND_BOTTOM` via `SetWindowPos(..., SWP_NOACTIVATE |
          SWP_SHOWWINDOW)` without calling `ShowWindow`.
        - Iconic (`WS_MINIMIZE`) windows require `ShowWindow(hwnd, SW_SHOWNOACTIVATE)` to clear `WS_MINIMIZE`,
          which normally requests `HWND_TOP` in `WM_WINDOWPOSCHANGING`. A strictly scoped `GWLP_WNDPROC` guard
          active only across that `ShowWindow` call rewrites `WM_WINDOWPOSCHANGING` to `HWND_BOTTOM` +
          `SWP_NOACTIVATE` (and returns `MA_NOACTIVATE` for `WM_MOUSEACTIVATE`), then immediately restores the
          original `WndProc`. Thus `hwnd` un-minimizes directly at `HWND_BOTTOM` without jumping over user apps
          or shell flyouts, while preserving configured `WS_EX_NOACTIVATE` afterwards so `no_activate=False`
          remains clickable and keyboard-accessible.
        """
        if _WIN32 is None or not hwnd:
            return
        u = _WIN32["user32"]
        self._park_local_activation()
        self._apply_taskbar_accessible_exstyle(hwnd, transient_noactivate=True)
        try:
            if is_window_iconic_hwnd(hwnd):
                orig_proc = _get_window_long_ptr(hwnd, GWLP_WNDPROC)
                if orig_proc:
                    @WNDPROC
                    def _noactivate_bottom_guard(h, msg, wp, lp):
                        if msg == WM_MOUSEACTIVATE:
                            return MA_NOACTIVATE
                        res = u.CallWindowProcW(ctypes.c_void_p(orig_proc), h, msg, wp, lp)
                        if msg == WM_WINDOWPOSCHANGING and lp:
                            try:
                                pos = _WINDOWPOS.from_address(lp)
                                pos.hwndInsertAfter = HWND_BOTTOM
                                pos.flags = (pos.flags | SWP_NOACTIVATE) & ~SWP_NOZORDER
                            except Exception:
                                pass
                        return res

                    guard_ptr = int(ctypes.cast(_noactivate_bottom_guard, ctypes.c_void_p).value or 0)
                    _set_window_long_ptr(hwnd, GWLP_WNDPROC, guard_ptr)
                    try:
                        u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                    finally:
                        _set_window_long_ptr(hwnd, GWLP_WNDPROC, orig_proc)
                else:
                    u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            u.SetWindowPos(
                hwnd,
                wt.HWND(HWND_BOTTOM),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
            self.root.update_idletasks()
        finally:
            self._apply_taskbar_accessible_exstyle(hwnd)
            self._park_local_activation()

    def _sync_tray_registration(self) -> bool:
        tip = self.last_snapshot["tooltip"] if self.last_snapshot is not None else None
        badge = self.last_snapshot["badge"] if self.last_snapshot is not None else None
        tray_ok = self.tray.ensure_registered(tooltip=tip, badge=badge)
        with suppress(Exception):
            self.btn_minimize.configure(
                text=self._t("tray.btn_minimize_tray" if tray_ok else "tray.btn_minimize_taskbar")
            )
        return tray_ok

    def _fallback_minimize_without_tray(
        self,
        *,
        reason: str | None = None,
    ) -> str:
        """Keep an accessible taskbar button or visible non-activating window when tray icon registration failed."""
        fg_before = get_foreground_hwnd()
        self.is_minimized_to_tray = False
        if reason is None:
            self._set_banner_key("tray.banner.fallback_unavailable", is_error=False)
        else:
            self._set_banner(reason, is_error=False)
        self._in_window_transition = True
        try:
            with self._nonactivating_guard():
                return self._fallback_minimize_surface()
        finally:
            self._in_window_transition = False
            self._record_unexpected_focus_change(fg_before)

    def _fallback_minimize_surface(self) -> str:
        """Place the window on the taskbar (minimized) or visibly at HWND_BOTTOM; caller holds the guard."""
        if _WIN32 is not None:
            self.root.update_idletasks()
            hwnd = _resolve_toplevel_hwnd(self.root)
            self.toplevel_hwnd = hwnd
            if hwnd:
                u = _WIN32["user32"]
                self._park_local_activation()
                self._apply_taskbar_accessible_exstyle(hwnd, transient_noactivate=True)
                u.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
                self.root.update_idletasks()
                if is_window_visible_hwnd(hwnd) and (
                    is_window_iconic_hwnd(hwnd) or self.root.state() == "iconic"
                ):
                    self._apply_taskbar_accessible_exstyle(hwnd)
                    self._park_local_activation()
                    self.window_surface_mode = "taskbar_minimized"
                    return self.window_surface_mode
                # Defensive fallback if minimized taskbar state was rejected by window manager:
                # map non-actively at HWND_BOTTOM so the window remains visibly reachable without stealing focus.
                self._map_window_nonactivating(hwnd)
                self.window_surface_mode = "visible_fallback"
                return self.window_surface_mode

        with suppress(Exception):
            self.root.iconify()
            if self.root.state() == "iconic":
                self.window_surface_mode = "taskbar_minimized"
                return self.window_surface_mode
        self.root.deiconify()
        self.window_surface_mode = "visible_fallback"
        return self.window_surface_mode

    def _sync_external_window_state(self) -> None:
        """Sync external titlebar/taskbar minimize or restore transitions safely on the Python pump loop."""
        if self.is_closing or self._in_window_transition:
            return
        with suppress(Exception):
            tk_state = self.root.state()
            if tk_state == "iconic" and self.window_surface_mode in ("visible", "visible_fallback"):
                if self._sync_tray_registration():
                    self.minimize_to_tray()
                else:
                    self.is_minimized_to_tray = False
                    self.window_surface_mode = "taskbar_minimized"
                    if _WIN32 is not None and self.toplevel_hwnd:
                        self._apply_taskbar_accessible_exstyle(self.toplevel_hwnd)
                    self._set_banner_key("tray.banner.fallback_kept_taskbar", is_error=False)
            elif tk_state == "normal" and self.window_surface_mode == "taskbar_minimized":
                self.is_minimized_to_tray = False
                self.window_surface_mode = "visible"

    def minimize_to_tray(self) -> str:
        """Hide window into the Windows system tray when registered; otherwise keep accessible on taskbar without focus theft."""
        if self.is_closing:
            return self.window_surface_mode
        fg_before = get_foreground_hwnd()
        if not self._sync_tray_registration():
            return self._fallback_minimize_without_tray()
        self._in_window_transition = True
        try:
            self.is_minimized_to_tray = True
            self.window_surface_mode = "tray"
            with self._nonactivating_guard():
                self.root.withdraw()
                self._park_local_activation()
            return self.window_surface_mode
        finally:
            self._in_window_transition = False
            self._record_unexpected_focus_change(fg_before)

    def restore_from_tray(self, *, activate: bool = True) -> str:
        """Restore the status window from the tray or taskbar.

        When `activate=False` or `self.no_activate=True`, maps the window via Win32
        `SW_SHOWNOACTIVATE` + `SWP_NOACTIVATE` so `GetForegroundWindow()` never changes.
        """
        if self.is_closing:
            return self.window_surface_mode
        fg_before = get_foreground_hwnd()
        self.is_minimized_to_tray = False
        self.window_surface_mode = "visible"
        should_activate = bool(activate and not self.no_activate)
        self._in_window_transition = True
        try:
            if not should_activate and _WIN32 is not None:
                with self._nonactivating_guard():
                    self.root.update_idletasks()
                    hwnd = _resolve_toplevel_hwnd(self.root)
                    self.toplevel_hwnd = hwnd
                    if hwnd:
                        self._map_window_nonactivating(hwnd)
                        return self.window_surface_mode
            if _WIN32 is not None and self.toplevel_hwnd:
                self._apply_taskbar_accessible_exstyle(self.toplevel_hwnd)
            self.root.deiconify()
            with suppress(Exception):
                self.root.state("normal")
            if should_activate:
                with suppress(Exception):
                    self.root.lift()
                if _WIN32 is not None and self.toplevel_hwnd:
                    u = _WIN32["user32"]
                    u.SetActiveWindow(self.toplevel_hwnd)
                    u.SetForegroundWindow(self.toplevel_hwnd)
            return self.window_surface_mode
        finally:
            self._in_window_transition = False
            if not should_activate:
                self._record_unexpected_focus_change(fg_before)

    def request_refresh(self, *, refresh_orca: bool = False) -> None:
        if self.is_closing:
            return
        if (
            (self._refresh_future is not None and not self._refresh_future.done())
            or (self._orca_retry_future is not None and not self._orca_retry_future.done())
            or (self._git_probe_future is not None and not self._git_probe_future.done())
        ):
            if refresh_orca:
                self._pending_refresh_orca = True
            return
        self._pending_refresh_orca = False
        self._refresh_future_epoch = self._snapshot_epoch
        self._refresh_future = self._executor.submit(
            self.backend.collect_snapshot,
            refresh_orca=refresh_orca,
            probe_http=True,
        )

    def _handle_tray_action(self, action: str) -> None:
        if action == "restore":
            self.restore_from_tray(activate=not self.no_activate)
        elif action == "restore_noactivate":
            self.restore_from_tray(activate=False)
        elif action == "minimize":
            self.minimize_to_tray()
        elif action == "tray_registration_lost":
            if self.is_minimized_to_tray and not self._sync_tray_registration():
                self._fallback_minimize_without_tray(reason=self._t("tray.banner.fallback_lost"))
        elif action == "refresh":
            self.request_refresh(refresh_orca=True)
        elif action == "toggle_delivery":
            cur = bool(((self.last_snapshot or {}).get("delivery") or {}).get("delivery_enabled"))
            try:
                self.backend.save_mammouth_delivery(enabled=not cur)
                self._apply_snapshot(self.backend.collect_snapshot(refresh_orca=False, probe_http=False))
            except Exception as error:
                self._set_banner_key("tray.banner.delivery_toggle_error", is_error=True, error=error)
                self.restore_from_tray(activate=not self.no_activate)
        elif action == "exit":
            self.exit_app()

    def _schedule_loops(self) -> None:
        self._pump_after_id = self.root.after(60, self._pump_loop)
        self._refresh_after_id = self.root.after(self.refresh_interval_ms, self._periodic_refresh_loop)

    def _process_pending_once(self) -> None:
        if self.is_closing:
            return
        self._sync_external_window_state()
        self.tray.pump_events()
        if self._orca_retry_future is not None and self._orca_retry_future.done():
            retry_fut = self._orca_retry_future
            retry_epoch = self._orca_retry_future_epoch
            self._orca_retry_future = None
            if not self.is_closing:
                with suppress(Exception):
                    self.btn_recovery_retry.configure(state=self._tk.NORMAL)
            if not self.is_closing and retry_epoch == self._orca_retry_epoch:
                try:
                    retry_res = retry_fut.result()
                except Exception as error:
                    self._set_banner_key("tray.banner.orca_retry_error", is_error=True, error=error)
                else:
                    rt_cancelled = bool(
                        isinstance(retry_res.get("runtime"), Mapping) and retry_res["runtime"].get("cancelled")
                    )
                    if not self.is_closing and retry_epoch == self._orca_retry_epoch and not rt_cancelled:
                        self._finish_ui_orca_retry_result(retry_res)
        if self._git_probe_future is not None and self._git_probe_future.done():
            git_fut = self._git_probe_future
            git_epoch = self._git_probe_future_epoch
            git_fp = self._git_probe_future_fp
            git_want_refresh = self._git_probe_future_refresh_projects
            self._git_probe_future = None
            if (
                not self.is_closing
                and self.git_guidance_window is not None
                and not self.git_guidance_window.is_closed
            ):
                with suppress(Exception):
                    self.git_guidance_window.set_probing_state(False)
            if not self.is_closing and git_epoch == self._git_probe_epoch:
                if git_fp != self._git_probe_context_fingerprint():
                    if self.git_guidance_window is not None and not self.git_guidance_window.is_closed:
                        self.recheck_git_guidance(refresh_projects=git_want_refresh)
                else:
                    try:
                        git_payload = git_fut.result()
                    except Exception as error:
                        if self.git_guidance_window is not None and not self.git_guidance_window.is_closed:
                            self.git_guidance_window.apply_git_status({
                                "ok": False,
                                "available": False,
                                "status": "unlaunchable",
                                "category": "unlaunchable",
                                "reason": "git_unlaunchable",
                                "detail": f"{type(error).__name__}: {error}",
                                "mingit_target_exe": self.backend.expected_per_user_mingit_dir(),
                            })
                    else:
                        if (
                            isinstance(git_payload, Mapping)
                            and not git_payload.get("cancelled")
                            and not self.is_closing
                            and git_epoch == self._git_probe_epoch
                            and git_fp == self._git_probe_context_fingerprint()
                        ):
                            self._finish_ui_git_probe_result(git_payload)
        if self._refresh_future is not None and self._refresh_future.done():
            fut = self._refresh_future
            fut_epoch = self._refresh_future_epoch
            self._refresh_future = None
            if not self.is_closing and fut_epoch == self._snapshot_epoch:
                with suppress(Exception):
                    snap = fut.result()
                    if not self.is_closing:
                        self._apply_snapshot(snap, preserve_editors=not self.is_minimized_to_tray)
        if (
            self._pending_refresh_orca
            and not self.is_closing
            and self._refresh_future is None
            and self._orca_retry_future is None
            and self._git_probe_future is None
        ):
            self._pending_refresh_orca = False
            self.request_refresh(refresh_orca=True)
        while not self.is_closing:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "tray_action":
                self._handle_tray_action(str(payload))

    def _pump_loop(self) -> None:
        self._pump_after_id = None
        if self.is_closing:
            return
        self._process_pending_once()
        if not self.is_closing:
            self._pump_after_id = self.root.after(60, self._pump_loop)

    def _periodic_refresh_loop(self) -> None:
        self._refresh_after_id = None
        if self.is_closing:
            return
        self.request_refresh(refresh_orca=False)
        if not self.is_closing:
            self._refresh_after_id = self.root.after(self.refresh_interval_ms, self._periodic_refresh_loop)

    def exit_app(self) -> None:
        """Close the Tray UI cleanly while leaving `server.py` and active Orca jobs running."""
        if self.is_closing:
            return
        self.is_closing = True
        self._pending_refresh_orca = False
        self._orca_retry_epoch += 1
        self._orca_cancel_state["closing"] = True
        self._orca_cancel_state["epoch"] = self._orca_retry_epoch
        self._git_probe_epoch += 1
        self._git_cancel_state["closing"] = True
        self._git_cancel_state["epoch"] = self._git_probe_epoch
        self._snapshot_epoch += 1
        self.close_git_guidance()
        for aid in (self._pump_after_id, self._refresh_after_id):
            if aid is not None:
                with suppress(Exception):
                    self.root.after_cancel(aid)
        self._pump_after_id = None
        self._refresh_after_id = None
        self.tray.stop()
        self.tray.on_action = None
        self.tray.get_menu_state = None
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._git_executor.shutdown(wait=False, cancel_futures=True)
        tk_var_cls = getattr(self._tk, "Variable", ())
        for attr_name in [k for k, v in list(self.__dict__.items()) if isinstance(v, tk_var_cls)]:
            with suppress(Exception):
                delattr(self, attr_name)
        with suppress(Exception):
            self.root.quit()
        with suppress(Exception):
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _cli_main(argv: Sequence[str] | None = None) -> int:
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("ORCA_MCP_BEARER_TOKEN", None)
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Windows System Tray Status & Settings UI for Agent Bridge (shares existing backend; no second scheduler)."
    )
    parser.add_argument(
        "--user-config",
        default=os.environ.get("BRIDGE_USER_CONFIG", ""),
        help="Path to per-user user-config.json (defaults to %%LOCALAPPDATA%%\\AgentBridge\\user-config.json when present).",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("BRIDGE_STATE_DIR", ""),
        help="Optional external state directory.",
    )
    parser.add_argument(
        "--orca-exe",
        default=os.environ.get("BRIDGE_ORCA_EXE", ""),
        help="Optional explicit path to orca.exe.",
    )
    parser.add_argument(
        "--start-minimized",
        action="store_true",
        help="Start hidden in the Windows system tray without opening or activating a window.",
    )
    parser.add_argument(
        "--no-activate",
        action="store_true",
        help="Use WS_EX_NOACTIVATE / SW_SHOWNOACTIVATE so the window never steals foreground focus.",
    )
    parser.add_argument(
        "--refresh-ms",
        type=int,
        default=3000,
        help="Background read-only status refresh interval in milliseconds (default: 3000).",
    )
    parser.add_argument(
        "--snapshot-json",
        action="store_true",
        help="Print one read-only JSON status snapshot to stdout and exit without opening UI.",
    )
    parser.add_argument(
        "--guided-orca-setup",
        action="store_true",
        help="Open the consent-driven Guided Orca Setup dialog after launching the window.",
    )
    args = parser.parse_args(argv)

    try:
        backend = TrayStatusBackend(
            user_config_path=args.user_config or None,
            state_dir=args.state_dir or None,
            orca_exe=args.orca_exe or None,
            allow_startup_recovery=not args.snapshot_json,
        )
    except (_user_config.UserConfigError, _orca_projects.ProjectOperationError, ValueError) as error:
        _user_config.write_cli_json({"ok": False, "error": str(error)}, stream=sys.stderr, indent=None)
        return 2

    if args.snapshot_json:
        snap = backend.collect_snapshot(refresh_orca=True, probe_http=True)
        _user_config.write_cli_json(snap)
        return 0

    resolved = backend.resolve_paths()
    if Win32TrayController.notify_existing_instance(
        resolved["state_root"],
        activate=not args.no_activate,
    ):
        return 0

    app = AgentBridgeTrayApp(
        backend,
        start_minimized=args.start_minimized,
        no_activate=args.no_activate,
        refresh_interval_ms=args.refresh_ms,
        guided_orca_setup=args.guided_orca_setup,
        defer_initial_orca_probe=True,
    )
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
