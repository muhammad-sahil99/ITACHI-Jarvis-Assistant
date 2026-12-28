"""A3 window helpers: filter the window list and validate app launches."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

MAX_WINDOWS = 200
MAX_LAUNCH_ARGS = 20


class WindowError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def filter_windows(windows: list[dict[str, Any]], title_contains: Any = None) -> list[dict[str, Any]]:
    needle = str(title_contains or "").strip().lower()
    out = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        title = str(window.get("title") or "")
        if needle and needle not in title.lower():
            continue
        out.append(window)
    out.sort(key=lambda w: (str(w.get("title") or "").lower(), int(w.get("pid") or 0)))
    return out[:MAX_WINDOWS]


def validate_launch(path: Any, args: Any = None, cwd: Any = None) -> dict[str, Any]:
    if not isinstance(path, str) or not path.strip():
        raise WindowError("bad_request", "An app path or name is required.")
    raw = path.strip()
    if "\x00" in raw or len(raw) > 2000:
        raise WindowError("bad_request", "The app path is not valid.")
    chosen = Path(raw).expanduser()
    has_separator = any(sep in raw for sep in ("/", "\\")) or (len(raw) > 1 and raw[1] == ":")
    if has_separator:
        resolved = chosen.resolve(strict=False)
        if not resolved.exists():
            raise WindowError("not_found", f"App not found: {resolved.name}")
        if resolved.is_dir():
            raise WindowError("bad_request", "The app path is a folder, not a program.")
        executable = str(resolved)
    else:
        found = shutil.which(raw)
        if not found:
            raise WindowError("not_found", f"App '{raw}' was not found on PATH.")
        executable = found
    argv = [executable]
    if args is not None:
        if not isinstance(args, list) or len(args) > MAX_LAUNCH_ARGS:
            raise WindowError("bad_request", f"args must be a list of up to {MAX_LAUNCH_ARGS} strings.")
        for item in args:
            if not isinstance(item, str) or "\x00" in item or len(item) > 1000:
                raise WindowError("bad_request", "Every argument must be text without null characters.")
            argv.append(item)
    work_dir = None
    if cwd not in (None, ""):
        candidate = Path(str(cwd)).expanduser()
        if not candidate.is_dir():
            raise WindowError("not_found", "The working folder does not exist.")
        work_dir = str(candidate.resolve())
    return {"path": executable, "argv": argv, "cwd": work_dir}


def window_summary(window: dict[str, Any]) -> str:
    title = " ".join(str(window.get("title") or "").split())[:80]
    rect = window.get("rect") or {}
    return f"hwnd={window.get('hwnd')} pid={window.get('pid')} {title!r} [{window.get('class_name') or ''}] {rect.get('width', 0)}x{rect.get('height', 0)}"
