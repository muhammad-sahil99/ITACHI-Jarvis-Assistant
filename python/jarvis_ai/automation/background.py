"""K13 background desktop input: click, type, key and scroll a window without moving
the mouse or taking focus.

Technique follows OpenSkydive-Windows (MIT, Copyright (c) 2026 cyanseek): target the
child window under the point, post window messages (WM_LBUTTONDOWN/UP, WM_CHAR,
WM_KEYDOWN/UP, WM_MOUSEWHEEL) with PostMessage, and put the user's foreground window
back when a UWP/WinUI control activates itself after an action. UIA patterns
(uia.py) are the first choice for buttons and text fields; this module is the
fallback for classic Win32 controls. Password fields are always refused.

Win32 calls run only on Windows. The message logic is tested on Linux with a fake
Win32 API object.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import time
from typing import Any

from .desktop_win import EXTENDED, MODIFIERS, VK
from .geometry import GeometryError, grid_to_pixel

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MOUSEWHEEL = 0x020A
ES_PASSWORD = 0x0020
GWL_STYLE = -16
CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
EM_GETPASSWORDCHAR = 0x00D2
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
MAX_TEXT = 10_000


class BackgroundError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


def make_lparam(lo: int, hi: int) -> int:
    """Pack two 16-bit coordinates into the lParam of a mouse message."""
    return ((int(hi) & 0xFFFF) << 16) | (int(lo) & 0xFFFF)


def utf16_units(text: str) -> list[int]:
    """UTF-16 code units, as WM_CHAR expects them (a non-BMP character gives two)."""
    raw = text.encode("utf-16-le", "surrogatepass")
    return [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]


def is_edit_class(name: Any) -> bool:
    lowered = str(name or "").lower()
    return "edit" in lowered or "textbox" in lowered or "scintilla" in lowered


class _Win32:
    """Thin ctypes binding of the user32 calls used here (Windows only)."""

    def __init__(self) -> None:
        user32 = ctypes.windll.user32
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.PostMessageW.restype = wt.BOOL
        user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(_POINT)]
        user32.ScreenToClient.restype = wt.BOOL
        user32.ChildWindowFromPointEx.argtypes = [wt.HWND, _POINT, wt.UINT]
        user32.ChildWindowFromPointEx.restype = wt.HWND
        user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = wt.LONG
        user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.GetForegroundWindow.restype = wt.HWND
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.IsWindowVisible.argtypes = [wt.HWND]
        user32.IsWindowVisible.restype = wt.BOOL
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.SetForegroundWindow.restype = wt.BOOL
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = wt.BOOL
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        self._u = user32

    def foreground(self) -> int:
        return int(self._u.GetForegroundWindow() or 0)

    def last_input_tick(self) -> int:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not self._u.GetLastInputInfo(ctypes.byref(info)):
            return 0
        return int(info.dwTime)

    def process_id(self, hwnd: int) -> int:
        pid = wt.DWORD(0)
        self._u.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(pid))
        return int(pid.value)

    def same_process(self, a: int, b: int) -> bool:
        if not a or not b:
            return False
        if a == b:
            return True
        pa, pb = self.process_id(a), self.process_id(b)
        return pa != 0 and pa == pb

    def is_visible(self, hwnd: int) -> bool:
        return bool(self._u.IsWindowVisible(wt.HWND(hwnd)))

    def set_foreground(self, hwnd: int) -> None:
        self._u.SetForegroundWindow(wt.HWND(hwnd))

    def screen_to_client(self, hwnd: int, x: int, y: int) -> tuple[int, int] | None:
        point = _POINT(int(x), int(y))
        if not self._u.ScreenToClient(wt.HWND(hwnd), ctypes.byref(point)):
            return None
        return int(point.x), int(point.y)

    def child_at(self, hwnd: int, cx: int, cy: int) -> int:
        child = self._u.ChildWindowFromPointEx(wt.HWND(hwnd), _POINT(int(cx), int(cy)), CWP_SKIPINVISIBLE | CWP_SKIPDISABLED)
        return int(child or 0)

    def class_name(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(128)
        self._u.GetClassNameW(wt.HWND(hwnd), buf, 128)
        return buf.value

    def style(self, hwnd: int) -> int:
        return int(self._u.GetWindowLongW(wt.HWND(hwnd), GWL_STYLE))

    def password_char(self, hwnd: int) -> int:
        return int(self._u.SendMessageW(wt.HWND(hwnd), EM_GETPASSWORDCHAR, 0, 0) or 0)

    def post(self, hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
        return bool(self._u.PostMessageW(wt.HWND(hwnd), msg, wparam, lparam))

    def bounds(self) -> dict[str, int]:
        return {
            "x": int(self._u.GetSystemMetrics(SM_XVIRTUALSCREEN)), "y": int(self._u.GetSystemMetrics(SM_YVIRTUALSCREEN)),
            "width": int(self._u.GetSystemMetrics(SM_CXVIRTUALSCREEN)), "height": int(self._u.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
        }


class BackgroundInput:
    """Posts input messages to a target window. The physical mouse and focus do not move."""

    def __init__(self, api: Any = None, sleep: Any = time.sleep):
        self._api = api
        self._sleep = sleep

    def _win(self) -> Any:
        if self._api is None:
            if os.name != "nt":
                raise BackgroundError("unsupported_platform", "Background desktop input runs only on Windows.")
            self._api = _Win32()
        return self._api

    def _pixel(self, api: Any, x: Any, y: Any) -> tuple[int, int]:
        try:
            return grid_to_pixel(api.bounds(), float(x), float(y))
        except (GeometryError, TypeError, ValueError, KeyError) as exc:
            raise BackgroundError("bad_request", f"x and y must be numbers from 0 to 1000 and the display must be readable: {exc}") from exc

    @staticmethod
    def _child_at_point(api: Any, root: int, px: int, py: int) -> int:
        """Deepest child window under the screen point, without WindowFromPoint (so overlaps do not matter)."""
        current = root
        for _ in range(12):
            mapped = api.screen_to_client(current, px, py)
            if mapped is None:
                break
            child = api.child_at(current, mapped[0], mapped[1])
            if not child or child == current:
                break
            current = child
        return current

    def _is_password(self, api: Any, hwnd: int) -> bool:
        try:
            if api.style(hwnd) & ES_PASSWORD:
                return True
            return api.password_char(hwnd) != 0
        except Exception:
            return True  # when the check fails, refuse instead of risking a password field

    def _focus_guard(self, api: Any, prev: int, target: int, before: int) -> dict[str, Any]:
        """If the target activated itself while the user did nothing, give the foreground back."""
        if not prev or prev == target or not api.is_visible(prev):
            return {}
        self._sleep(0.04)
        if api.last_input_tick() != before:
            return {}  # the user is working; never fight the user's focus
        current = api.foreground()
        if current == prev or not api.same_process(current, target):
            return {}
        info: dict[str, Any] = {"app_self_activated": True}
        api.set_foreground(prev)
        self._sleep(0.025)
        if api.last_input_tick() == before and api.foreground() != prev:
            api.set_foreground(prev)
            self._sleep(0.02)
        info["focus_restored"] = api.foreground() == prev
        return info

    @staticmethod
    def _posted(api: Any, hwnd: int, msg: int, wparam: int, lparam: int) -> None:
        if not api.post(hwnd, msg, wparam, lparam):
            raise BackgroundError("window_gone", "The target window did not accept the input message.")

    def click(self, hwnd: int, x: Any, y: Any, button: str = "left", double: bool = False) -> dict[str, Any]:
        if button not in ("left", "right"):
            raise BackgroundError("bad_request", "button must be left or right.")
        api = self._win()
        root = int(hwnd)
        px, py = self._pixel(api, x, y)
        prev, before = api.foreground(), api.last_input_tick()
        child = self._child_at_point(api, root, px, py)
        mapped = api.screen_to_client(child, px, py)
        if mapped is None:
            raise BackgroundError("coordinate_failed", "Could not map the point into the target window.")
        lparam = make_lparam(mapped[0], mapped[1])
        if button == "right":
            down, up, flag, dispatch = WM_RBUTTONDOWN, WM_RBUTTONUP, 2, "win32_post_rightclick"
        else:
            down, up, flag, dispatch = WM_LBUTTONDOWN, WM_LBUTTONUP, 1, "win32_post_click"
        self._posted(api, child, down, flag, lparam)
        self._sleep(0.025)
        self._posted(api, child, up, 0, lparam)
        if double and button == "left":
            self._sleep(0.025)
            self._posted(api, child, WM_LBUTTONDBLCLK, 1, lparam)
            self._sleep(0.025)
            self._posted(api, child, WM_LBUTTONUP, 0, lparam)
            dispatch = "win32_post_doubleclick"
        extra = self._focus_guard(api, prev, root, before)
        return {"dispatch": dispatch, "x": px, "y": py, **extra}

    def type(self, hwnd: int, x: Any, y: Any, text: Any) -> dict[str, Any]:
        if not isinstance(text, str) or not text or len(text) > MAX_TEXT or "\x00" in text:
            raise BackgroundError("bad_text", "Text must be 1 to 10000 characters without a null character.")
        api = self._win()
        root = int(hwnd)
        px, py = self._pixel(api, x, y)
        prev, before = api.foreground(), api.last_input_tick()
        child = self._child_at_point(api, root, px, py)
        if child == root or not is_edit_class(api.class_name(child)):
            raise BackgroundError("no_field", "No text field is under that point in the target window.")
        if self._is_password(api, child):
            raise BackgroundError("password_blocked", "Password fields are never filled in the background.")
        units = utf16_units(text)
        for unit in units:
            self._posted(api, child, WM_CHAR, unit, 0)
        extra = self._focus_guard(api, prev, root, before)
        return {"dispatch": "win32_post_char", "chars": len(text), "units": len(units), "field_hwnd": child, **extra}

    def key(self, hwnd: int, key: Any, x: Any = None, y: Any = None) -> dict[str, Any]:
        parts = [p.strip().lower() for p in str(key or "").split("+") if p.strip()]
        if len(parts) != 1:
            raise BackgroundError("bad_keys", "Background keys support one key only; a shortcut needs foreground input.")
        name = parts[0]
        if name in MODIFIERS or name not in VK:
            raise BackgroundError("bad_keys", "Unsupported key name.")
        api = self._win()
        root = int(hwnd)
        target = root
        if x is not None and y is not None:
            px, py = self._pixel(api, x, y)
            child = self._child_at_point(api, root, px, py)
            if child == root or not is_edit_class(api.class_name(child)):
                raise BackgroundError("no_field", "No text field is under that point in the target window.")
            if self._is_password(api, child):
                raise BackgroundError("password_blocked", "Password fields are never used in the background.")
            target = child
        prev, before = api.foreground(), api.last_input_tick()
        vk = int(VK[name])
        if name == "enter" and not is_edit_class(api.class_name(target)):
            raise BackgroundError("bad_keys", "Enter in the background needs a text field point (x, y).")
        self._posted(api, target, WM_KEYDOWN, vk, 1)
        if vk == 0x0D and is_edit_class(api.class_name(target)):
            api.post(target, WM_CHAR, 0x0D, 1)
        self._sleep(0.02)
        api.post(target, WM_KEYUP, vk, 0xC0000001 if vk in EXTENDED else 1)
        extra = self._focus_guard(api, prev, root, before)
        return {"dispatch": "win32_post_key", "key": name, **extra}

    def scroll(self, hwnd: int, x: Any, y: Any, notches: Any) -> dict[str, Any]:
        try:
            n = int(notches)
        except (TypeError, ValueError) as exc:
            raise BackgroundError("bad_request", "notches must be a whole number.") from exc
        if n == 0:
            raise BackgroundError("bad_request", "notches must not be 0.")
        n = max(-30, min(30, n))
        api = self._win()
        root = int(hwnd)
        px, py = self._pixel(api, x, y)
        prev, before = api.foreground(), api.last_input_tick()
        child = self._child_at_point(api, root, px, py)
        delta = n * 120  # positive notches scroll up, as with a mouse wheel
        wparam = ((delta & 0xFFFFFFFF) << 16) & 0xFFFFFFFF
        # WM_MOUSEWHEEL takes screen coordinates in lParam, not client coordinates.
        self._posted(api, child, WM_MOUSEWHEEL, wparam, make_lparam(px, py))
        extra = self._focus_guard(api, prev, root, before)
        return {"dispatch": "win32_post_wheel", "notches": n, "x": px, "y": py, **extra}
