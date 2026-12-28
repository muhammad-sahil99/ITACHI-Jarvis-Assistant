"""E5 plugin authoring, sandbox test, install and rollback.

Plugins are small Python files with `def run(args, ctx)`. A test runs the
plugin in a separate Python process with `-I`, a clean environment (no
JARVIS secrets or home path), a temporary work folder, a time limit and an
output limit. Install only happens after a passing test. Rollback restores
the backup of the previous installed version.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_CODE_BYTES = 200_000
MAX_OUTPUT_CHARS = 20_000
DEFAULT_TIMEOUT = 10.0
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")

SDK_PATH = Path(__file__).with_name("plugin_sdk.py")

_RUNNER = r"""
import importlib.util, json, sys

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

sdk_path, plugin_path, args_path, work_dir = sys.argv[1:5]
sdk = load("jarvis_plugin_sdk", sdk_path)
try:
    plugin = load("jarvis_plugin", plugin_path)
    run = getattr(plugin, "run", None)
    if not callable(run):
        print(json.dumps(sdk.fail("bad_plugin", "plugin.py must define run(args, ctx).")))
    else:
        with open(args_path, encoding="utf-8") as handle:
            args = json.load(handle)
        ctx = sdk.PluginContext(work_dir)
        result = sdk.normalize_result(run(args, ctx))
        text = json.dumps(result, ensure_ascii=False, default=str)
        if len(text) > 200000:
            text = json.dumps(sdk.fail("too_large", "Plugin result is too large."))
        print(text)
except Exception as exc:
    print(json.dumps(sdk.fail("plugin_error", type(exc).__name__ + ": " + str(exc)[:300])))
"""


class PluginActionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_name(name: Any) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name.strip().lower()):
        raise PluginActionError("bad_request", "Plugin names use lowercase letters, numbers, dash and underscore (2 to 40 characters) and start with a letter.")
    return name.strip().lower()


def _src_dir(home: Path | str, name: str) -> Path:
    return Path(home) / "plugin-src" / name


def _installed_dir(home: Path | str, name: str) -> Path:
    return Path(home) / "plugins" / name


def _backups_dir(home: Path | str, name: str) -> Path:
    return Path(home) / "plugins" / ".backups" / name


def _read_manifest(directory: Path) -> dict[str, Any] | None:
    path = directory / "plugin.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _version(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PluginActionError("bad_request", "version must be an integer from 1 to 999999.") from exc
    if not 1 <= number <= 999_999:
        raise PluginActionError("bad_request", "version must be an integer from 1 to 999999.")
    return number


def create_plugin(home: Path | str, name: Any, code: Any, description: Any = "", version: Any = None) -> dict[str, Any]:
    clean = validate_name(name)
    if not isinstance(code, str) or not code.strip() or "\x00" in code:
        raise PluginActionError("bad_request", "Plugin code is required.")
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise PluginActionError("too_large", f"Plugin code must be at most {MAX_CODE_BYTES} bytes.")
    if description not in (None, "") and (not isinstance(description, str) or len(description) > 500 or "\x00" in description):
        raise PluginActionError("bad_request", "description must be text up to 500 characters.")
    directory = _src_dir(home, clean)
    existing = _read_manifest(directory)
    if version is None:
        clean_version = (int(existing.get("version") or 0) + 1) if existing else 1
    else:
        clean_version = _version(version)
    directory.mkdir(parents=True, exist_ok=True)
    now = _now()
    manifest = {
        "name": clean, "description": str(description or (existing or {}).get("description") or "").strip()[:500],
        "version": clean_version, "created_at": (existing or {}).get("created_at") or now, "updated_at": now,
    }
    (directory / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (directory / "plugin.py").write_text(code, encoding="utf-8")
    return {"ok": True, "method": "plugins.create", **manifest}


def list_plugins(home: Path | str) -> dict[str, Any]:
    root = Path(home)
    src_root, inst_root, backup_root = root / "plugin-src", root / "plugins", root / "plugins" / ".backups"
    names: set[str] = set()
    if src_root.is_dir():
        names.update(p.name for p in src_root.iterdir() if p.is_dir() and _read_manifest(p) is not None)
    if inst_root.is_dir():
        names.update(p.name for p in inst_root.iterdir() if p.is_dir() and not p.name.startswith(".") and _read_manifest(p) is not None)
    plugins = []
    for name in sorted(names):
        src = _read_manifest(src_root / name)
        installed = _read_manifest(inst_root / name)
        bdir = backup_root / name
        backups = sorted(p.name for p in bdir.iterdir() if p.is_dir()) if bdir.is_dir() else []
        latest = (src or installed or {})
        plugins.append({
            "name": name, "authored": src is not None, "installed": installed is not None,
            "version": (src or {}).get("version"), "installed_version": (installed or {}).get("version"),
            "description": latest.get("description", ""), "backups": len(backups), "updated_at": latest.get("updated_at", ""),
        })
    return {"ok": True, "method": "plugins.list", "plugins": plugins}


def get_plugin(home: Path | str, name: Any) -> dict[str, Any]:
    clean = validate_name(name)
    src_dir = _src_dir(home, clean)
    inst_dir = _installed_dir(home, clean)
    directory, source = (src_dir, "source") if (src_dir / "plugin.json").is_file() else (inst_dir, "installed")
    manifest = _read_manifest(directory)
    if manifest is None or not (directory / "plugin.py").is_file():
        raise PluginActionError("not_found", f"Plugin '{clean}' was not found.")
    return {"ok": True, "method": "plugins.get", **manifest, "source": source, "code": (directory / "plugin.py").read_text(encoding="utf-8", errors="replace")}


def _sdk_path() -> str:
    sdk = SDK_PATH
    if not sdk.is_file():
        raise PluginActionError("sdk_missing", "The plugin SDK file was not found.")
    return str(sdk)


def _run_sandbox(plugin_file: Path, args: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise PluginActionError("bad_request", "args must be an object.")
    try:
        args_text = json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise PluginActionError("bad_request", "args must be JSON data.") from exc
    if len(args_text) > 20_000:
        raise PluginActionError("too_large", "args are too large.")
    timeout = max(1.0, min(30.0, float(timeout_s)))
    with tempfile.TemporaryDirectory(prefix="jarvis-plugin-") as tmp:
        root = Path(tmp)
        runner = root / "runner.py"
        runner.write_text(_RUNNER, encoding="utf-8")
        args_file = root / "args.json"
        args_file.write_text(args_text, encoding="utf-8")
        work = root / "work"
        work.mkdir()
        env = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PATH": os.environ.get("PATH", "")}
        if os.name == "nt":
            env["SYSTEMROOT"] = os.environ.get("SystemRoot", "")
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(runner), _sdk_path(), str(plugin_file), str(args_file), str(work)],
                cwd=str(work), env=env, capture_output=True, text=True, timeout=timeout,
                encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise PluginActionError("timeout", f"The plugin did not finish in {timeout:g} seconds.") from exc
        except OSError as exc:
            raise PluginActionError("sandbox_failed", f"The plugin sandbox could not start: {type(exc).__name__}") from exc
        output = (proc.stdout or "")[:MAX_OUTPUT_CHARS]
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        result = None
        for line in reversed(lines):
            if line.startswith("{"):
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    result = value
                    break
        if result is None:
            raise PluginActionError("bad_output", "The plugin did not print a JSON result." + (f" Exit code {proc.returncode}." if proc.returncode else ""))
        if not isinstance(result.get("ok"), bool):
            raise PluginActionError("bad_output", "The plugin result has no ok flag.")
        return result


def test_plugin(home: Path | str, name: Any, args: Any = None, timeout_s: Any = DEFAULT_TIMEOUT) -> dict[str, Any]:
    clean = validate_name(name)
    src = _src_dir(home, clean)
    directory = src if (src / "plugin.json").is_file() else _installed_dir(home, clean)
    manifest = _read_manifest(directory)
    if manifest is None or not (directory / "plugin.py").is_file():
        raise PluginActionError("not_found", f"Plugin '{clean}' was not found.")
    try:
        timeout = float(timeout_s if timeout_s is not None else DEFAULT_TIMEOUT)
    except (TypeError, ValueError) as exc:
        raise PluginActionError("bad_request", "timeout_s must be a number.") from exc
    result = _run_sandbox(directory / "plugin.py", args or {}, timeout)
    return {
        "ok": bool(result.get("ok")), "method": "plugins.test", "name": clean, "version": manifest.get("version"),
        "result": result.get("result"), "error": result.get("error"),
    }


def install_plugin(home: Path | str, name: Any) -> dict[str, Any]:
    clean = validate_name(name)
    src = _src_dir(home, clean)
    manifest = _read_manifest(src)
    if manifest is None or not (src / "plugin.py").is_file():
        raise PluginActionError("not_found", f"No authored plugin named '{clean}'. Create it first.")
    test = test_plugin(home, clean, {})
    if not test.get("ok"):
        error = test.get("error") or {}
        message = error.get("message") if isinstance(error, dict) else str(error or "Test failed.")
        raise PluginActionError("test_failed", f"The plugin test failed, so nothing was installed: {str(message)[:200]}")
    root = Path(home)
    inst_parent = root / "plugins"
    inst_parent.mkdir(parents=True, exist_ok=True)
    installed = _installed_dir(home, clean)
    backup_name = ""
    backup_path: Path | None = None
    previous = _read_manifest(installed)
    if previous is not None:
        bdir = _backups_dir(home, clean)
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
        backup_name = f"{stamp}-v{previous.get('version', 0)}"
        backup_path = bdir / backup_name
        shutil.copytree(installed, backup_path)
    staging = inst_parent / f".staging-{clean}-{os.getpid()}-{int(time.time() * 1000)}"
    try:
        shutil.copytree(src, staging)
        if installed.exists():
            shutil.rmtree(installed)
        staging.replace(installed)
    except OSError as exc:
        if backup_path is not None and backup_path.is_dir() and not installed.exists():
            try:
                shutil.copytree(backup_path, installed)
            except OSError:
                pass
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise PluginActionError("install_failed", f"The plugin could not be installed: {type(exc).__name__}") from exc
    return {"ok": True, "method": "plugins.install", "name": clean, "version": manifest.get("version"), "backup": backup_name}


def rollback_plugin(home: Path | str, name: Any) -> dict[str, Any]:
    clean = validate_name(name)
    bdir = _backups_dir(home, clean)
    backups = sorted(p for p in bdir.iterdir() if p.is_dir()) if bdir.is_dir() else []
    if not backups:
        raise PluginActionError("no_backup", f"No backup exists for plugin '{clean}'.")
    latest = backups[-1]
    manifest = _read_manifest(latest) or {"version": None}
    installed = _installed_dir(home, clean)
    try:
        if installed.exists():
            shutil.rmtree(installed)
        shutil.copytree(latest, installed)
        shutil.rmtree(latest)
    except OSError as exc:
        raise PluginActionError("rollback_failed", f"The plugin could not be rolled back: {type(exc).__name__}") from exc
    return {"ok": True, "method": "plugins.rollback", "name": clean, "version": manifest.get("version"), "restored_from": latest.name, "backups_left": len(backups) - 1}


def run_plugin(home: Path | str, name: Any, args: Any = None, timeout_s: Any = DEFAULT_TIMEOUT) -> dict[str, Any]:
    clean = validate_name(name)
    installed = _installed_dir(home, clean)
    manifest = _read_manifest(installed)
    if manifest is None or not (installed / "plugin.py").is_file():
        raise PluginActionError("not_installed", f"Plugin '{clean}' is not installed.")
    try:
        timeout = float(timeout_s if timeout_s is not None else DEFAULT_TIMEOUT)
    except (TypeError, ValueError) as exc:
        raise PluginActionError("bad_request", "timeout_s must be a number.") from exc
    result = _run_sandbox(installed / "plugin.py", args or {}, timeout)
    return {
        "ok": bool(result.get("ok")), "method": "plugins.run", "name": clean, "version": manifest.get("version"),
        "result": result.get("result"), "error": result.get("error"),
    }


def sdk_docs() -> dict[str, Any]:
    return {
        "ok": True, "sdk_module": "jarvis_plugin_sdk", "entry": "def run(args, ctx): ...",
        "helpers": ["ok(result, **extra)", "fail(code, message)", "require(args, key, kind=str)", "PluginContext(work_dir)"],
        "context": ["ctx.work_dir", "ctx.write_text(rel, text)", "ctx.read_text(rel)", "ctx.list_files()"],
        "rules": [
            "Return ok(...) or fail(code, message) from run.",
            "The sandbox runs a separate Python process with -I, a clean environment, a temporary work folder, a time limit and an output limit.",
            "ctx file helpers refuse paths outside the work folder.",
            "Install runs the sandbox test first; rollback restores the previous installed copy.",
        ],
    }
