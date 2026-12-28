"""E6 plugin SDK: small helpers for plugin authors.

A plugin is a file with `def run(args, ctx): ...` that returns ok(...) or
fail(...). The sandbox runner loads this module as `jarvis_plugin_sdk`.
Plugins run in a separate Python process with a clean environment and a
temporary work folder; ctx file helpers stay inside that folder.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 1_000_000
MAX_FILES = 200

__all__ = ["PluginError", "PluginContext", "ok", "fail", "require", "normalize_result"]


class PluginError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def ok(result: Any = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True, "result": result}
    out.update(extra)
    return out


def fail(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": str(code)[:60], "message": str(message)[:300]}}


def require(args: Any, key: str, kind: type = str) -> Any:
    if not isinstance(args, dict) or key not in args or args[key] is None:
        raise PluginError("bad_request", f"Missing argument: {key}")
    value = args[key]
    if kind is str:
        if not isinstance(value, str) or not value.strip():
            raise PluginError("bad_request", f"Argument '{key}' must be non-empty text.")
    elif not isinstance(value, kind):
        raise PluginError("bad_request", f"Argument '{key}' has the wrong type.")
    return value


class PluginContext:
    """Only the temporary work folder is reachable through this context."""

    def __init__(self, work_dir: str | Path):
        self.work_dir = Path(work_dir).resolve()

    def _inside(self, rel: Any) -> Path:
        if not isinstance(rel, str) or not rel.strip() or "\x00" in rel or len(rel) > 300:
            raise PluginError("bad_request", "A relative file name is required.")
        candidate = (self.work_dir / rel).resolve(strict=False)
        if candidate != self.work_dir and self.work_dir not in candidate.parents:
            raise PluginError("path_outside", "Plugins can only use their own work folder.")
        return candidate

    def write_text(self, rel: Any, content: Any, max_bytes: int = MAX_FILE_BYTES) -> str:
        target = self._inside(rel)
        if not isinstance(content, str):
            raise PluginError("bad_request", "content must be text.")
        data = content.encode("utf-8")
        if len(data) > min(MAX_FILE_BYTES, int(max_bytes)):
            raise PluginError("too_large", "The file is too large.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target.relative_to(self.work_dir))

    def read_text(self, rel: Any, max_bytes: int = MAX_FILE_BYTES) -> str:
        target = self._inside(rel)
        if not target.is_file():
            raise PluginError("not_found", "That file does not exist in the work folder.")
        if target.stat().st_size > min(MAX_FILE_BYTES, int(max_bytes)):
            raise PluginError("too_large", "The file is too large.")
        return target.read_text(encoding="utf-8", errors="replace")

    def list_files(self) -> list[str]:
        out: list[str] = []
        for path in sorted(self.work_dir.rglob("*")):
            if path.is_file():
                out.append(path.relative_to(self.work_dir).as_posix())
                if len(out) >= MAX_FILES:
                    break
        return out


def normalize_result(value: Any) -> dict[str, Any]:
    """Turn any plugin return value into the result envelope."""
    if not isinstance(value, dict):
        return ok(value)
    if "ok" not in value:
        return ok(value)
    if not isinstance(value.get("ok"), bool):
        return fail("bad_result", "Plugin result 'ok' must be true or false.")
    if value["ok"]:
        return {"ok": True, "result": value.get("result"), **{k: v for k, v in value.items() if k not in ("ok", "result")}}
    error = value.get("error")
    if isinstance(error, dict):
        return fail(str(error.get("code") or "plugin_error"), str(error.get("message") or "The plugin failed."))
    return fail("plugin_error", str(error or "The plugin failed."))
