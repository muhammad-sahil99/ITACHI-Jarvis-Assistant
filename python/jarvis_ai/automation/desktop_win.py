"""Windows desktop driver: native input, pointer pinning, foreground guards, GDI capture.

This is an adaptation of OpenSky's native.js technique (MIT) to ctypes, with
normalized 0..1000 coordinates mapped by geometry.grid_to_pixel. It is meant
to run in the worker's own Windows session. It cannot be executed in this Linux
workspace; compile and logic checks only here.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import struct
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .geometry import GeometryError, grid_to_pixel
from .humanize import DEFAULT_TIMING, Timing, typing_plan
from .safety import InputPaused, foreground_ok


class DesktopError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------- Win32 structures (only used on Windows) ----------
ULONG_PTR = ctypes.c_size_t

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0

VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "shift": 0x10, "ctrl": 0x11, "control": 0x11,
    "alt": 0x12, "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "delete": 0x2E, "del": 0x2E, "win": 0x5B, "meta": 0x5B,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): ord(str(d)) for d in range(10)},
    ";": 0xBA, "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE, "/": 0xBF, "`": 0xC0, "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
}
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D}
MODIFIERS = {"shift", "ctrl", "control", "alt", "win", "meta"}


def _bind():
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = wt.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wt.BOOL
    user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wt.UINT
    user32.ClipCursor.argtypes = [ctypes.POINTER(RECT)]
    user32.ClipCursor.restype = wt.BOOL
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(RECT)]
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsIconic.argtypes = [wt.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM), wt.LPARAM]
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.GetDC.argtypes = [wt.HWND]
    user32.GetDC.restype = wt.HDC
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi32.BitBlt.restype = wt.BOOL
    gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
    return user32, gdi32


def _screen_bounds(user32: Any) -> dict[str, int]:
    return {
        "x": int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN)),
        "y": int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN)),
        "width": int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)),
        "height": int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
    }


def _window_title(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _window_class(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _process_name(pid: int) -> str:
    """H6: process file name for a window, so excluded-app process rules can match."""
    if os.name != "nt" or not pid:
        return ""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value.rsplit("\\", 1)[-1]
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


class WindowsDesktopDriver:
    def __init__(self, timing: Timing = DEFAULT_TIMING):
        if os.name != "nt":
            raise DesktopError("unsupported_platform", "The Windows desktop driver only runs on Windows.")
        self.user32, self.gdi32 = _bind()
        self.timing = timing

    def bounds(self) -> dict[str, int]:
        return _screen_bounds(self.user32)

    def cursor(self) -> tuple[int, int]:
        point = POINT()
        if not self.user32.GetCursorPos(ctypes.byref(point)):
            raise DesktopError("cursor", "Windows did not report the pointer position.")
        return int(point.x), int(point.y)

    def _send(self, inp: INPUT) -> None:
        sent = self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        if sent != 1:
            raise InputPaused("Windows blocked the input event. The target may be elevated or the desktop is locked.")

    def _mouse(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
        inp = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx, dy, ctypes.c_uint32(data & 0xFFFFFFFF).value, flags, 0, 0))
        self._send(inp)

    def _key(self, vk: int, up: bool = False, extended: bool | None = None) -> None:
        scan = 0
        if vk in EXTENDED or (extended is True):
            flags = KEYEVENTF_EXTENDEDKEY | (KEYEVENTF_KEYUP if up else 0)
        else:
            flags = KEYEVENTF_KEYUP if up else 0
        inp = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, scan, flags, 0, 0))
        self._send(inp)

    def _unicode_unit(self, unit: int, up: bool) -> None:
        inp = INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, unit, KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), 0, 0))
        self._send(inp)

    def _absolute_move(self, px: int, py: int) -> None:
        b = self.bounds()
        if not (b["x"] <= px < b["x"] + b["width"] and b["y"] <= py < b["y"] + b["height"]):
            raise GeometryError("The point is outside the worker display.")
        nx = int(round((px - b["x"]) * 65535 / max(1, b["width"] - 1)))
        ny = int(round((py - b["y"]) * 65535 / max(1, b["height"] - 1)))
        self._mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)

    def _pin(self, px: int, py: int) -> None:
        rect = RECT(px, py, px + 1, py + 1)
        if not self.user32.ClipCursor(ctypes.byref(rect)):
            raise InputPaused("Windows would not pin the pointer to the target. Another program may hold the input.")
        # ClipCursor clips the area; the pointer may still be outside. Move it inside and verify.
        self._absolute_move(px, py)
        time.sleep(0.015)
        if self.cursor() != (px, py):
            self.user32.ClipCursor(None)
            raise InputPaused("The pointer moved off target before the click.")

    def _unpin(self) -> None:
        try:
            self.user32.ClipCursor(None)
        except Exception:
            pass

    def move_grid(self, x: float, y: float) -> dict[str, Any]:
        px, py = grid_to_pixel(self.bounds(), x, y)
        self.user32.SetCursorPos(px, py)
        if self.cursor() != (px, py):
            raise InputPaused("The pointer did not land on the target.")
        return {"x": px, "y": py}

    def click_grid(self, x: float, y: float, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        px, py = grid_to_pixel(self.bounds(), x, y)
        down = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
        up = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP
        if clicks not in (1, 2):
            raise DesktopError("bad_request", "Click count must be one or two.")
        self._pin(px, py)
        try:
            for i in range(clicks):
                if self.cursor() != (px, py):
                    raise InputPaused("The pointer moved off target.")
                self._mouse(down)
                time.sleep(self.timing.press_ms[0] / 1000.0 if button == "right" else 0.045)
                self._mouse(up)
                if i + 1 < clicks:
                    time.sleep(0.07)
        finally:
            self._unpin()
        return {"x": px, "y": py, **self.foreground()}

    def scroll(self, dy: int) -> dict[str, Any]:
        """Positive dy scrolls down the page; each unit is one wheel notch."""
        try:
            notches = max(-30, min(30, int(dy)))
        except (TypeError, ValueError) as exc:
            raise DesktopError("bad_request", "Scroll amount must be an integer.") from exc
        self._mouse(MOUSEEVENTF_WHEEL, data=-notches * 120)
        return {"notches": notches, **self.foreground()}

    def press(self, keys: str) -> dict[str, Any]:
        chord = [k.strip().lower() for k in str(keys or "").split("+") if k.strip()]
        if not chord or len(chord) > 4 or any(k not in VK for k in chord):
            raise DesktopError("bad_keys", "Unsupported key combination.")
        if any(k in MODIFIERS for k in chord[1:]):
            raise DesktopError("bad_keys", "Modifier keys must come first in the shortcut.")
        held: list[str] = []
        try:
            for key in chord:
                vk = VK[key]
                self._key(vk, up=False, extended=bool(vk in EXTENDED))
                held.append(key)
                time.sleep(0.02)
        finally:
            for key in reversed(held):
                try:
                    self._key(VK[key], up=True, extended=bool(VK[key] in EXTENDED))
                except Exception:
                    pass
        return {"keys": "+".join(chord), **self.foreground()}

    def type_text(self, text: str, expected_hwnd: int | None = None, *, rhythm: bool = True, should_stop: Any = None, progress: Any = None) -> dict[str, Any]:
        if not isinstance(text, str) or len(text) > 10_000 or "\x00" in text:
            raise DesktopError("bad_text", "Text is too long or contains a null character.")
        hwnd = self.user32.GetForegroundWindow()
        if expected_hwnd is not None and hwnd != expected_hwnd:
            raise InputPaused("The foreground window changed before typing.")
        plan = typing_plan(text, timing=self.timing) if rhythm else [(c, 0.0) for c, _ in typing_plan(text, timing=self.timing)]
        typed = 0
        last_progress = time.monotonic()
        for chunk, delay in plan:
            if callable(should_stop) and should_stop():
                raise DesktopError("stopped", "JARVIS was stopped by the user.")
            if self.user32.GetForegroundWindow() != hwnd:
                raise InputPaused("The foreground window changed while typing.")
            if rhythm and delay:
                time.sleep(delay)
            if chunk == "\n":
                self._key(VK["enter"], up=False)
                self._key(VK["enter"], up=True)
                typed += 1
                continue
            units = chunk.encode("utf-16-le")
            for i in range(0, len(units), 2):
                unit = int.from_bytes(units[i:i + 2], "little")
                self._unicode_unit(unit, False)
                self._unicode_unit(unit, True)
            typed += len(chunk)
            now = time.monotonic()
            if callable(progress) and (now - last_progress >= 0.2 or typed >= len(text)):
                last_progress = now
                try:
                    progress(typed, len(text))
                except Exception:
                    pass
        return {"typed": len(text), **self.foreground()}

    def foreground(self) -> dict[str, Any]:
        hwnd = int(self.user32.GetForegroundWindow() or 0)
        pid = wt.DWORD(0)
        if hwnd:
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return {"hwnd": hwnd, "pid": int(pid.value), "process": _process_name(int(pid.value)), "title": _window_title(self.user32, hwnd) if hwnd else "", "class_name": _window_class(self.user32, hwnd) if hwnd else ""}

    def focus(self, title_contains: str) -> dict[str, Any]:
        needle = (title_contains or "").strip().lower()
        if not needle:
            raise DesktopError("bad_request", "A window title is required.")
        found: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def callback(hwnd, _lparam):
            if self.user32.IsWindowVisible(hwnd) and needle in _window_title(self.user32, hwnd).lower():
                found.append(int(hwnd))
                return False
            return True

        self.user32.EnumWindows(enum_proc(callback), 0)
        if not found:
            raise DesktopError("window_not_found", f"No visible window title contains '{title_contains}'.")
        hwnd = found[0]
        self.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        self.user32.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        if int(self.user32.GetForegroundWindow() or 0) != hwnd:
            raise DesktopError("focus_failed", "Windows did not bring the window to the front.")
        return {"hwnd": hwnd, "title": _window_title(self.user32, hwnd)}

    def release_input(self) -> None:
        self._unpin()

    def list_windows(self, include_untitled: bool = False) -> list[dict[str, Any]]:
        """A3: visible top-level windows with title, class, process and screen rectangle."""
        found: list[dict[str, Any]] = []
        enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def callback(hwnd, _lparam):
            try:
                if not self.user32.IsWindowVisible(hwnd):
                    return True
                title = _window_title(self.user32, hwnd)
                if not title and not include_untitled:
                    return True
                rect = RECT()
                self.user32.GetWindowRect(hwnd, ctypes.byref(rect))
                width = max(0, int(rect.right) - int(rect.left))
                height = max(0, int(rect.bottom) - int(rect.top))
                if width <= 0 or height <= 0:
                    return True
                pid = wt.DWORD(0)
                self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                found.append({
                    "hwnd": int(hwnd), "title": title, "class_name": _window_class(self.user32, hwnd),
                    "pid": int(pid.value), "process": _process_name(int(pid.value)), "minimized": bool(self.user32.IsIconic(hwnd)),
                    "rect": {"x": int(rect.left), "y": int(rect.top), "width": width, "height": height},
                })
            except Exception:
                pass
            return len(found) < 400

        self.user32.EnumWindows(enum_proc(callback), 0)
        return found

    def launch(self, argv: list[str], cwd: str | None = None) -> dict[str, Any]:
        """A3: start an app in the user's session; returns its process id."""
        if not argv:
            raise DesktopError("bad_request", "An app path is required.")
        try:
            proc = subprocess.Popen(argv, cwd=cwd, close_fds=True)
        except FileNotFoundError as exc:
            raise DesktopError("not_found", "The app could not be found.") from exc
        except OSError as exc:
            raise DesktopError("launch_failed", f"The app could not start: {type(exc).__name__}") from exc
        return {"pid": int(proc.pid), "app": argv[0]}

    def screenshot(self, path: Path | str | None = None, region: dict[str, int] | None = None, mask_rects: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        b = self.bounds()
        region = region or b
        x = max(b["x"], int(region["x"]))
        y = max(b["y"], int(region["y"]))
        w = min(b["x"] + b["width"] - x, int(region["width"]))
        h = min(b["y"] + b["height"] - y, int(region["height"]))
        if w <= 0 or h <= 0:
            raise GeometryError("The capture region is outside the worker display.")
        hdc = self.user32.GetDC(0)
        mem = self.gdi32.CreateCompatibleDC(hdc)
        bmp = self.gdi32.CreateCompatibleBitmap(hdc, w, h)
        old = self.gdi32.SelectObject(mem, bmp)
        try:
            if not self.gdi32.BitBlt(mem, 0, 0, w, h, hdc, x, y, SRCCOPY):
                raise DesktopError("capture_failed", "Windows could not copy the screen image.")
            # H6: paint excluded windows black before reading the pixels back.
            for mask in mask_rects or []:
                try:
                    mx = max(x, int(mask.get("x", 0)))
                    my = max(y, int(mask.get("y", 0)))
                    mw = min(x + w, int(mask.get("x", 0)) + int(mask.get("width", 0))) - mx
                    mh = min(y + h, int(mask.get("y", 0)) + int(mask.get("height", 0))) - my
                    if mw > 0 and mh > 0:
                        self.gdi32.PatBlt(mem, mx - x, my - y, mw, mh, 0x00000042)  # BLACKNESS
                except Exception:
                    pass
            header = BITMAPINFOHEADER()
            header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            header.biWidth = w
            header.biHeight = -h
            header.biPlanes = 1
            header.biBitCount = 32
            header.biCompression = 0
            buf = ctypes.create_string_buffer(w * h * 4)
            if self.gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(header), DIB_RGB_COLORS) == 0:
                raise DesktopError("capture_failed", "Windows could not read the screen image.")
            data = buf.raw
        finally:
            self.gdi32.SelectObject(mem, old)
            self.gdi32.DeleteObject(bmp)
            self.gdi32.DeleteDC(mem)
            self.user32.ReleaseDC(0, hdc)
        target = Path(path) if path else Path(os.environ.get("TEMP", ".")) / f"jarvis-screen-{uuid.uuid4().hex[:10]}.bmp"
        target.parent.mkdir(parents=True, exist_ok=True)
        size = 14 + 40 + len(data)
        with open(target, "wb") as f:
            f.write(struct.pack("<2sIHHI", b"BM", size, 0, 0, 54))
            f.write(struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, len(data), 0, 0, 0, 0))
            f.write(data)
        return {"path": str(target), "width": w, "height": h, "display": b, **self.foreground()}
