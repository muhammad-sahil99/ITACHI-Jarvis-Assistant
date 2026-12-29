"""H6: privacy guard. Three parts, all local:

- An excluded-app list (title or process pattern). Desktop actions and captures
  that touch a matching window are refused with `excluded_app`.
- Screenshot masking: matching windows are painted black in screen captures.
- A "screen or mic in use" indicator that the app shows while JARVIS captures
  or controls the screen, or records the microphone.

Settings live in `privacy_guard.json` (atomic write, 0600)."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_RULES: list[dict[str, str]] = [
    {"pattern": "keepass", "match": "process"},
    {"pattern": "keepassxc", "match": "process"},
    {"pattern": "1password", "match": "process"},
    {"pattern": "onepassword", "match": "process"},
    {"pattern": "bitwarden", "match": "process"},
    {"pattern": "lastpass", "match": "process"},
    {"pattern": "dashlane", "match": "process"},
    {"pattern": "enpass", "match": "process"},
    {"pattern": "protonpass", "match": "process"},
    {"pattern": "password", "match": "title"},
    {"pattern": "authenticator", "match": "title"},
    {"pattern": "2fa", "match": "title"},
    {"pattern": "online banking", "match": "title"},
    {"pattern": "recovery code", "match": "title"},
]
MAX_RULES = 100


class GuardError(RuntimeError):
    """A guard rule is not valid, or an action touched an excluded app."""

    def __init__(self, message: str, code: str = "bad_request"):
        super().__init__(message)
        self.code = code
        self.message = message


def _normalize_process(process: str) -> str:
    text = str(process or "").strip().strip('"').lower()
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    if text.endswith(".exe"):
        text = text[:-4]
    return text


def _validate_rules(rules: Any) -> list[dict[str, str]]:
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise GuardError(f"rules must be a list of 0 to {MAX_RULES} app patterns.")
    clean: list[dict[str, str]] = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise GuardError(f"rules[{index}] must be an object with pattern and match.")
        pattern = " ".join(str(rule.get("pattern") or "").split()).lower()
        match = str(rule.get("match") or "").strip().lower()
        if not pattern or len(pattern) > 120:
            raise GuardError(f"rules[{index}].pattern must be text of 1 to 120 characters.")
        if match not in ("title", "process"):
            raise GuardError(f"rules[{index}].match must be 'title' or 'process'.")
        entry = {"pattern": pattern, "match": match}
        if entry not in clean:
            clean.append(entry)
    return clean


def _defaults() -> dict[str, Any]:
    return {"version": 1, "enabled": True, "mask_screenshots": True, "rules": [dict(r) for r in DEFAULT_RULES]}


class PrivacyGuard:
    VERSION = 1

    def __init__(self, home: Path | str, emit: Callable[[str, Any], None] | None = None,
                 features: Callable[[str], bool] | None = None, clock: Callable[[], float] = time.time):
        self.home = Path(home)
        self.path = self.home / "privacy_guard.json"
        self.emit = emit or (lambda _n, _d: None)
        self.features = features or (lambda _fid: True)
        self.clock = clock
        self._lock = threading.Lock()
        self._screen: dict[str, int] = {}
        self._mic: dict[str, int] = {}
        self._updated_at = 0.0

    # ---------- settings ----------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return _defaults()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GuardError("privacy_guard.json could not be read as JSON. Fix or move the file aside.") from exc
        if not isinstance(raw, dict):
            raise GuardError("privacy_guard.json must be an object.")
        enabled = raw.get("enabled", True)
        mask = raw.get("mask_screenshots", True)
        if not isinstance(enabled, bool) or not isinstance(mask, bool):
            raise GuardError("privacy_guard.json enabled and mask_screenshots must be true or false.")
        return {"version": self.VERSION, "enabled": enabled, "mask_screenshots": mask, "rules": _validate_rules(raw.get("rules", []))}

    def _save(self, data: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="guard-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, "enabled": data["enabled"], "mask_screenshots": data["mask_screenshots"], "rules": data["rules"]}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _view(data: dict[str, Any]) -> dict[str, Any]:
        return {"version": data["version"], "enabled": data["enabled"], "mask_screenshots": data["mask_screenshots"], "rules": [dict(r) for r in data["rules"]]}

    def active(self) -> bool:
        return self.features("H6")

    def rules(self) -> dict[str, Any]:
        with self._lock:
            return self._view(self._load())

    def set_rules(self, patch: Any) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise GuardError("patch must be an object with enabled, mask_screenshots and/or rules.")
        allowed = {"enabled", "mask_screenshots", "rules"}
        unknown = [key for key in patch if key not in allowed]
        if unknown:
            raise GuardError("Unknown guard setting: " + ", ".join(sorted(str(k) for k in unknown)))
        with self._lock:
            data = self._load()
            if "enabled" in patch:
                if not isinstance(patch["enabled"], bool):
                    raise GuardError("enabled must be true or false.")
                data["enabled"] = patch["enabled"]
            if "mask_screenshots" in patch:
                if not isinstance(patch["mask_screenshots"], bool):
                    raise GuardError("mask_screenshots must be true or false.")
                data["mask_screenshots"] = patch["mask_screenshots"]
            if "rules" in patch:
                data["rules"] = _validate_rules(patch["rules"])
            self._save(data)
            return self._view(data)

    # ---------- exclusion checks ----------
    def is_excluded(self, title: str = "", process: str = "") -> dict[str, str] | None:
        if not self.active():
            return None
        try:
            data = self.rules()
        except GuardError:
            return {"pattern": "guard", "match": "settings"}  # damaged settings fail closed
        if not data["enabled"]:
            return None
        low_title = str(title or "").lower()
        base = _normalize_process(process)
        for rule in data["rules"]:
            pattern = rule["pattern"]
            if rule["match"] == "title" and pattern in low_title:
                return dict(rule)
            if rule["match"] == "process" and base and (pattern == base or pattern in base):
                return dict(rule)
        return None

    def check_foreground(self, foreground: dict[str, Any] | None, action: str) -> None:
        """Raise GuardError(excluded_app) when the window matches an excluded app."""
        fg = foreground if isinstance(foreground, dict) else {}
        title = str(fg.get("title") or "")
        process = str(fg.get("process") or fg.get("process_name") or "")
        match = self.is_excluded(title, process)
        if match:
            who = title or process or "this window"
            raise GuardError(
                f"{action} is blocked: the window '{who}' matches the excluded-app rule '{match['pattern']}' ({match['match']}). "
                "Close the app or remove the rule before JARVIS can touch it.",
                "excluded_app",
            )

    def mask_rects(self, windows: Any, region: dict[str, int] | None = None) -> list[dict[str, Any]]:
        """Rectangles of excluded windows to paint black in a screenshot."""
        if not self.active() or not isinstance(windows, list):
            return []
        try:
            data = self.rules()
        except GuardError:
            return []
        if not data["enabled"] or not data["mask_screenshots"]:
            return []
        out: list[dict[str, Any]] = []
        bx, by, bw, bh = (int(region[k]) for k in ("x", "y", "width", "height")) if isinstance(region, dict) else (None, None, None, None)
        for window in windows:
            if not isinstance(window, dict):
                continue
            match = self.is_excluded(str(window.get("title") or ""), str(window.get("process") or ""))
            if not match:
                continue
            rect = window.get("rect")
            if not isinstance(rect, dict):
                continue
            try:
                x, y = int(rect.get("x", 0)), int(rect.get("y", 0))
                w, h = int(rect.get("width", 0)), int(rect.get("height", 0))
            except (TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            if bx is not None and by is not None and bw is not None and bh is not None:
                x1, y1 = max(x, bx), max(y, by)
                x2, y2 = min(x + w, bx + bw), min(y + h, by + bh)
                x, y, w, h = x1, y1, x2 - x1, y2 - y1
            if w > 0 and h > 0:
                out.append({"x": x, "y": y, "width": w, "height": h, "pattern": match["pattern"]})
        return out

    # ---------- in-use indicator ----------
    def _view_in_use(self) -> dict[str, Any]:
        return {
            "screen": bool(self._screen), "mic": bool(self._mic),
            "screen_reasons": sorted(self._screen), "mic_reasons": sorted(self._mic),
            "updated_at": self._updated_at,
        }

    def _notify(self) -> None:
        self._updated_at = self.clock()
        try:
            self.emit("guard.indicator", self._view_in_use())
        except Exception:
            pass

    def in_use(self) -> dict[str, Any]:
        with self._lock:
            return self._view_in_use()

    @contextlib.contextmanager
    def screen_use(self, reason: str) -> Iterator[None]:
        """Mark the screen as in use while JARVIS captures or controls it."""
        if not self.active():
            yield
            return
        key = (" ".join(str(reason or "screen").split()) or "screen")[:60]
        with self._lock:
            self._screen[key] = self._screen.get(key, 0) + 1
            self._notify()
        try:
            yield
        finally:
            with self._lock:
                count = self._screen.get(key, 0) - 1
                if count <= 0:
                    self._screen.pop(key, None)
                else:
                    self._screen[key] = count
                self._notify()

    def set_mic(self, active: Any, reason: str = "voice input") -> dict[str, Any]:
        if not isinstance(active, bool):
            raise GuardError("active must be true or false.")
        if not self.active():
            return self.in_use()
        key = (" ".join(str(reason or "voice input").split()) or "voice input")[:60]
        with self._lock:
            if active:
                self._mic[key] = 1
            else:
                self._mic.pop(key, None)
            self._notify()
            return self._view_in_use()

    def status(self) -> dict[str, Any]:
        with self._lock:
            in_use = self._view_in_use()
        try:
            rules = self.rules()
            error = ""
        except GuardError as exc:
            rules = _defaults() | {"rules": []}
            error = exc.message
        return {"ok": True, "enabled": self.active(), "in_use": in_use, "rules": rules, "error": error}
