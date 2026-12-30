"""Action execution and independent verification for desktop, browser and local tools."""
from __future__ import annotations

import contextlib
import os
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .browser import BrowserError, HumanBrowser
from .desktop_win import DesktopError, WindowsDesktopDriver
from .geometry import GeometryError, pixel_to_grid
from .humanize import normalize_timing
from .pacing import PacingTable
from .safety import InputPaused


# The one list of browser and desktop operations. Dispatch and tools.list both use it.
BROWSER_OPS = [
    "open_tab", "open_window", "navigate", "click", "double_click", "right_click", "dom_click", "hover", "drag",
    "check", "type", "select", "upload", "canvas_click", "scroll", "press", "read", "diagnose", "verify", "parallel",
    "extract_table", "extract_list", "extract_paginated", "watch_add", "watch_list", "watch_remove",
    "network", "locate", "target_plan", "list_tabs", "close_tab", "tab_group", "history", "bookmarks",
    "zoom", "downloads", "claim_tab", "release_tab", "screenshot",
]
DESKTOP_OPS = [
    "click", "double_click", "right_click", "move", "scroll", "press", "type", "focus", "screenshot", "observe",
    "list_windows", "launch", "uia_tree", "uia_invoke", "uia_type", "dialogs", "dialog_answer",
    "bg_click", "bg_type", "bg_key", "bg_scroll",
]
BG_OPS = ("bg_click", "bg_type", "bg_key", "bg_scroll")
TERMINAL_OPS = ["start", "run", "read", "list", "stop"]
FILE_OPS = ["read", "write", "edit", "copy", "move", "rename", "delete", "list", "search"]
OFFICE_APPS = ["word", "excel", "powerpoint", "outlook", "access"]
WEB_OPS = ["search", "fetch"]

# Feature switch for each newer operation. Older operations have no entry (always on).
OP_FEATURES = {
    "open_window": "B2", "tab_group": "B2", "history": "B2", "bookmarks": "B2", "zoom": "B2", "downloads": "B2",
    "hover": "B3", "drag": "B3", "check": "B3", "upload": "B3", "canvas_click": "B3",
    "extract_table": "B4", "extract_list": "B4", "extract_paginated": "B4",
    "watch_add": "B5", "watch_list": "B5", "watch_remove": "B5",
    "network": "B6", "locate": "B6", "target_plan": "B6",
    "claim_tab": "B1", "release_tab": "B1",
    "screenshot": "A2",
}
DESKTOP_OP_FEATURES = {
    "list_windows": "A3", "launch": "A3", "uia_tree": "A2", "uia_invoke": "A2", "uia_type": "A1",
    "dialogs": "A2", "dialog_answer": "A2",
    "bg_click": "K13", "bg_type": "K13", "bg_key": "K13", "bg_scroll": "K13",
}
FILE_OP_FEATURES = {
    "read": "A5", "write": "A5", "edit": "A5", "copy": "A5", "move": "A5", "rename": "A5", "delete": "A5",
    "list": "A6", "search": "A6",
}


class ActionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AutomationService:
    def __init__(self, home: Path | str, emit: Any = None, features: Any = None, api_lookup: Any = None,
                 skill_lookup: Any = None, vision_lookup: Any = None, action_hook: Any = None, web_transport: Any = None,
                 guard: Any = None):
        self.home = Path(home)
        self.emit = emit or (lambda _n, _d: None)
        self._lock = threading.Lock()
        self._desktop: WindowsDesktopDriver | None = None
        self._background: Any = None
        self._browsers: dict[str, HumanBrowser] = {}
        self._pacing: PacingTable | None = None
        self._terminals: Any = None
        self._office: Any = None
        self._uia: Any = None
        self._stop_flag = threading.Event()
        self.api_lookup = api_lookup
        self.skill_lookup = skill_lookup
        self.vision_lookup = vision_lookup
        self.action_hook = action_hook
        # H6: excluded-app checks, screenshot masking and the in-use indicator.
        self.guard = guard
        # C6: tests pass a scripted transport here; production uses urllib.
        self.web_transport = web_transport
        if features is not None:
            self._feature = features
        else:
            from ..features import FeatureStore

            snapshot = FeatureStore(self.home).load()
            self._feature = lambda fid: bool(snapshot.get(fid, False))

    def enabled(self, feature_id: str) -> bool:
        return bool(self._feature(feature_id))

    def _require_feature(self, feature_id: str) -> None:
        if feature_id and not self.enabled(feature_id):
            raise ActionError("feature_disabled", f"The {feature_id} feature switch is off.")

    # ---------- H6 privacy guard ----------
    def _screen_use(self, method: str) -> Any:
        if self.guard is not None and (method.startswith("desktop.") or method == "browser.screenshot"):
            return self.guard.screen_use(method)
        return contextlib.nullcontext()

    def _guard_check(self, foreground: Any, action: str) -> None:
        if self.guard is None:
            return
        from ..guard import GuardError

        try:
            self.guard.check_foreground(foreground if isinstance(foreground, dict) else {}, action)
        except GuardError as exc:
            raise ActionError(exc.code, exc.message) from exc

    def _mask_rects(self, desktop: Any) -> list[dict[str, Any]]:
        if self.guard is None:
            return []
        try:
            return self.guard.mask_rects(desktop.list_windows(include_untitled=True), None)
        except Exception:
            return []

    # ---------- A8 global stop ----------
    def stop(self) -> dict[str, Any]:
        self._stop_flag.set()
        with self._lock:
            desktop = self._desktop
            terminals = self._terminals
        if desktop is not None:
            try:
                desktop.release_input()
            except Exception:
                pass
        if terminals is not None:
            try:
                terminals.stop_all()
            except Exception:
                pass
        self.emit("automation.stopped", {"stopped": True})
        return self.stop_status()

    def resume(self) -> dict[str, Any]:
        self._stop_flag.clear()
        self.emit("automation.resumed", {"stopped": False})
        return self.stop_status()

    def stop_status(self) -> dict[str, Any]:
        with self._lock:
            browsers = len(self._browsers)
            terminals = self._terminals
        sessions = 0
        if terminals is not None:
            try:
                sessions = len(terminals.list().get("sessions") or [])
            except Exception:
                sessions = 0
        return {"ok": True, "stopped": self._stop_flag.is_set(), "browser_profiles": browsers, "terminal_sessions": sessions}

    def _check_stop(self) -> None:
        if self._stop_flag.is_set():
            raise ActionError("stopped", "JARVIS was stopped by the user. Resume before starting new actions.")

    def background(self) -> Any:
        """K13 background input driver (lazy; tests inject a fake here)."""
        if self._background is None:
            from .background import BackgroundInput

            self._background = BackgroundInput()
        return self._background

    def desktop(self) -> WindowsDesktopDriver:
        with self._lock:
            if self._desktop is None:
                try:
                    self._desktop = WindowsDesktopDriver()
                except DesktopError:
                    raise
                except Exception as exc:
                    raise ActionError("desktop_unavailable", f"The desktop driver could not start: {type(exc).__name__}") from exc
            return self._desktop

    def _pacing_table(self) -> PacingTable:
        if self._pacing is None:
            self._pacing = PacingTable(self.home)
        return self._pacing

    def _timing_host(self, browser: Any, args: dict[str, Any]) -> str:
        """Site for the fast-timing safety check: the action URL, or the tab's open page."""
        url = str(args.get("url") or "")
        if url:
            try:
                host = (urllib.parse.urlsplit(url).hostname or "").lower()
            except ValueError:
                host = ""
            if host:
                return host
        tab_id = str(args.get("tab_id") or "")
        getter = getattr(browser, "tab_host", None)
        if tab_id and callable(getter):
            try:
                return str(getter(tab_id) or "").lower()
            except Exception:
                return ""
        return ""

    def browser(self, profile: str = "default", headless: bool = False) -> HumanBrowser:
        profile = "".join(ch for ch in (profile or "default") if ch.isalnum() or ch in "-_") or "default"
        with self._lock:
            if profile not in self._browsers:
                self._pacing_table()
                self._browsers[profile] = HumanBrowser(
                    self.home / "browser-profiles" / profile, headless=headless,
                    features=self._feature, emit=self.emit, pacing=self._pacing,
                    should_stop=self._stop_flag.is_set,
                )
            return self._browsers[profile]

    def terminals(self) -> Any:
        with self._lock:
            if self._terminals is None:
                from ..terminal import TerminalManager

                self._terminals = TerminalManager(should_stop=self._stop_flag.is_set, emit=self.emit)
            return self._terminals

    def office(self) -> Any:
        with self._lock:
            if self._office is None:
                from ..office import OfficeRunner

                self._office = OfficeRunner()
            return self._office

    def uia(self) -> Any:
        with self._lock:
            if self._uia is None:
                from .uia import UiaClient

                self._uia = UiaClient()
            return self._uia

    def screen_png(self) -> bytes:
        """A2: capture the worker screen as PNG bytes for vision input."""
        from .images import ImageError, bmp_to_png

        try:
            d = self.desktop()
        except DesktopError as exc:
            raise ActionError(exc.code, exc.message) from exc
        capture = self.guard.screen_use("screen capture") if self.guard is not None else contextlib.nullcontext()
        with capture:
            shot = d.screenshot(mask_rects=self._mask_rects(d))
        path = Path(str(shot.get("path") or ""))
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ActionError("capture_failed", "The screen image could not be read.") from exc
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        try:
            return bmp_to_png(raw)
        except ImageError as exc:
            raise ActionError("capture_failed", str(exc)) from exc

    def _hook(self, method: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        """E3: tell the observer about a successful action. Never breaks the action."""
        if self.action_hook is None:
            return
        try:
            self.action_hook(method, args, result)
        except Exception:
            pass

    def execute(self, method: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        try:
            self._check_stop()
            with self._screen_use(method):
                if method.startswith("browser."):
                    result = self._browser_action(method, args)
                elif method.startswith("desktop."):
                    result = self._desktop_action(method, args)
                elif method.startswith("terminal."):
                    result = self._terminal_action(method, args)
                elif method.startswith("file."):
                    result = self._file_action(method, args)
                elif method.startswith("office."):
                    result = self._office_action(method, args)
                elif method.startswith("web."):
                    result = self._web_action(method, args)
                else:
                    raise ActionError("unknown_action", f"Unknown action method: {method}")
            if isinstance(result, dict) and result.get("ok") is not False:
                self._hook(method, args, result)
            return result
        except ActionError:
            raise
        except BrowserError as exc:
            raise ActionError(exc.code, exc.message) from exc
        except DesktopError as exc:
            raise ActionError(exc.code, exc.message) from exc
        except InputPaused as exc:
            raise ActionError("input_paused", str(exc)) from exc
        except GeometryError as exc:
            raise ActionError("bad_geometry", str(exc)) from exc

    @staticmethod
    def _state(verified: bool, unknown: bool = False) -> str:
        """H1 three-state result: verified, failed or unknown."""
        if verified:
            return "verified"
        return "unknown" if unknown else "failed"

    def verify(self, method: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        try:
            if method == "browser" or method.startswith("browser."):
                browser = self.browser(str(args.get("profile") or "default"))
                result = browser.verify(str(args.get("tab_id") or ""), args.get("expect") or {})
                verified = bool(result.get("verified"))
                return {"verified": verified, "state": self._state(verified), "method": "browser.observe", "checks": result.get("checks", []), "evidence": result.get("evidence", {})}
            if method == "desktop" or method.startswith("desktop."):
                d = self.desktop()
                fg = d.foreground()
                expect = args.get("expect") or {}
                checks: list[dict[str, Any]] = []
                if expect.get("title_contains"):
                    needle = str(expect["title_contains"])
                    checks.append({"name": "title_contains", "ok": needle.lower() in fg.get("title", "").lower(), "detail": needle})
                if not checks:
                    checks.append({"name": "window_open", "ok": bool(fg.get("hwnd")), "detail": fg.get("title", "")})
                verified = all(c["ok"] for c in checks)
                evidence: dict[str, Any] = dict(fg)
                if expect.get("screenshot") or args.get("screenshot"):
                    try:
                        shot = d.screenshot(mask_rects=self._mask_rects(d))
                        evidence["screenshot"] = shot.get("path")
                        evidence["screen_size"] = [shot.get("width"), shot.get("height")]
                    except Exception as exc:
                        checks.append({"name": "screenshot", "ok": False, "detail": type(exc).__name__})
                        verified = False
                return {"verified": verified, "state": self._state(verified), "method": "desktop.observe", "checks": checks, "evidence": evidence}
            if method in ("file", "terminal", "office") or method.startswith(("file.", "terminal.", "office.")):
                return self._verify_local(method, args)
            if method == "web" or method.startswith("web."):
                return self._verify_web(method, args)
            raise ActionError("unknown_action", f"Cannot verify method: {method}")
        except ActionError:
            raise
        except BrowserError as exc:
            raise ActionError(exc.code, exc.message) from exc
        except DesktopError as exc:
            raise ActionError(exc.code, exc.message) from exc
        except InputPaused as exc:
            raise ActionError("input_paused", str(exc)) from exc
        except GeometryError as exc:
            raise ActionError("bad_geometry", str(exc)) from exc

    def _verify_local(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        action_method = str(args.get("method") or method)
        if "." not in action_method:
            action_method = f"{action_method}.{args.get('action') or ''}"
        prefix, _, op = action_method.partition(".")
        call_args = args.get("call_args") if isinstance(args.get("call_args"), dict) else {}
        evidence = args.get("evidence") if isinstance(args.get("evidence"), dict) else {}
        if prefix == "file":
            self._require_feature(FILE_OP_FEATURES.get(op, "A5"))
            from ..files import FileActionError, verify_action

            try:
                result = verify_action(f"file.{op}", call_args, evidence)
            except FileActionError as exc:
                raise ActionError(exc.code, exc.message) from exc
            return {**result, "state": self._state(bool(result.get("verified")))}
        if prefix == "terminal":
            self._require_feature("A4")
            from ..terminal import TerminalError

            try:
                result = self.terminals().verify(evidence, args.get("expect") or {})
            except TerminalError as exc:
                raise ActionError(exc.code, exc.message) from exc
            return {**result, "state": self._state(bool(result.get("verified")))}
        if prefix == "office":
            self._require_feature("A7")
            from ..office import OfficeError

            try:
                result = self.office().verify(op, evidence.get("action") or call_args.get("action"), call_args, evidence)
            except OfficeError as exc:
                raise ActionError(exc.code, exc.message) from exc
            return {**result, "state": self._state(bool(result.get("verified")))}
        raise ActionError("unknown_action", f"Cannot verify method: {action_method}")

    # ---------- C6 web research ----------
    def _web_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        op = method.split(".", 1)[1]
        if op not in WEB_OPS:
            raise ActionError("unknown_action", f"Unknown web action: {method}")
        self._require_feature("C6")
        from ..web import WebError, fetch_page, search_web

        try:
            if op == "fetch":
                try:
                    max_chars = max(200, min(20000, int(args.get("max_chars", 4000))))
                except (TypeError, ValueError) as exc:
                    raise ActionError("bad_request", "max_chars must be a number from 200 to 20000.") from exc
                return fetch_page(args.get("url"), max_chars, transport=self.web_transport)
            return search_web(args.get("query"), args.get("max_results", 5), transport=self.web_transport)
        except WebError as exc:
            raise ActionError(exc.code, exc.message) from exc

    @staticmethod
    def _web_needles(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, (list, tuple)):
            return [str(v) for v in value if str(v)]
        return [str(value)]

    def _verify_web(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        action_method = str(args.get("method") or method)
        op = action_method.split(".", 1)[1] if "." in action_method else action_method
        self._require_feature("C6")
        from ..web import WebError, fetch_page

        expect = args.get("expect") if isinstance(args.get("expect"), dict) else {}
        evidence = args.get("evidence") if isinstance(args.get("evidence"), dict) else {}
        call_args = args.get("call_args") if isinstance(args.get("call_args"), dict) else {}
        checks: list[dict[str, Any]] = []
        if op == "search":
            results = evidence.get("results") if isinstance(evidence.get("results"), list) else []
            checks.append({"name": "results", "ok": len(results) > 0, "detail": f"{len(results)} result(s)"})
            text = " ".join(
                f"{r.get('title', '')} {r.get('snippet', '')} {r.get('url', '')}" for r in results if isinstance(r, dict)
            ).lower()
            for needle in self._web_needles(expect.get("text_contains")):
                checks.append({"name": "text_contains", "ok": needle.lower() in text, "detail": needle})
            for needle in self._web_needles(expect.get("text_absent")):
                checks.append({"name": "text_absent", "ok": needle.lower() not in text, "detail": needle})
            verified = all(c["ok"] for c in checks)
            return {"verified": verified, "state": self._state(verified), "method": "web.observe", "checks": checks, "evidence": evidence}
        # web.fetch: read the page again and check what it shows now.
        try:
            again = fetch_page(call_args.get("url") or evidence.get("url"), transport=self.web_transport)
        except WebError as exc:
            return {"verified": False, "unknown": True, "state": "unknown", "method": "web.observe", "checks": [{"name": "reachable", "ok": False, "detail": exc.message}], "evidence": evidence}
        page_text = (again.get("text") or "").lower()
        page_title = (again.get("title") or "").lower()
        if expect.get("title_contains"):
            needle = str(expect["title_contains"]).lower()
            checks.append({"name": "title_contains", "ok": needle in page_title, "detail": str(expect["title_contains"])})
        for needle in self._web_needles(expect.get("text_contains")):
            checks.append({"name": "text_contains", "ok": needle.lower() in page_text, "detail": needle})
        for needle in self._web_needles(expect.get("text_absent")):
            checks.append({"name": "text_absent", "ok": needle.lower() not in page_text, "detail": needle})
        if not checks:
            checks.append({"name": "page_text", "ok": bool(again.get("text")), "detail": f"{len(again.get('text') or '')} characters"})
        verified = all(c["ok"] for c in checks)
        return {
            "verified": verified, "state": self._state(verified), "method": "web.observe", "checks": checks,
            "evidence": {**evidence, "read_back": {"title": again.get("title"), "chars": len(again.get("text") or "")}},
        }

    def submit_two_factor(self, args: dict[str, Any]) -> dict[str, Any]:
        """H5: enter a one-time code the user gave. The code is never stored or returned."""
        try:
            browser = self.browser(str(args.get("profile") or "default"))
            return browser.two_factor(str(args.get("tab_id") or ""), args.get("code"))
        except BrowserError as exc:
            raise ActionError(exc.code, exc.message) from exc

    def close(self) -> None:
        for browser in list(self._browsers.values()):
            try:
                browser.close()
            except Exception:
                pass
        self._browsers.clear()
        with self._lock:
            terminals = self._terminals
        if terminals is not None:
            try:
                terminals.stop_all()
            except Exception:
                pass

    # ---------- browser dispatch ----------
    def _browser_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        original = dict(args)
        browser = self.browser(str(original.get("profile") or "default"), headless=bool(original.get("headless", False)))
        op = method.split(".", 1)[1]
        if op not in BROWSER_OPS:
            raise ActionError("unknown_action", f"Unknown browser action: {method}")
        feature = OP_FEATURES.get(op)
        if feature and not self._feature(feature):
            raise ActionError("feature_disabled", f"The {feature} feature switch is off.")
        # Timing preset per browser action: "normal" (default) or "fast" for safe sites.
        timing = original.pop("timing", None)
        try:
            timing_name = normalize_timing(timing)
        except ValueError as exc:
            raise ActionError("bad_request", str(exc)) from exc
        if timing_name == "fast":
            if not self._feature("B7"):
                raise ActionError("feature_disabled", "The B7 feature switch is off.")
            host = self._timing_host(browser, original)
            if not host:
                raise ActionError("bad_request", "Fast timing needs a known site address.")
            if not self._pacing_table().allows_fast(host, time.time()):
                raise ActionError("rate_limited", f"{host} needs the normal pace. Fast timing is only for sites with no rate-limit record.")
        if op == "parallel":
            inner = original.get("ops") or []
            if isinstance(inner, list):
                # One timing preset for the whole batch; inner ops may not override it.
                for item in inner:
                    if isinstance(item, dict) and item.get("timing") not in (None, "", "normal"):
                        raise ActionError("bad_request", "Set timing on the parallel call, not on its steps.")
        if op == "target_plan":
            return self._target_plan(browser, original)
        if op == "screenshot":
            return browser.execute({"op": "screenshot", "args": {k: v for k, v in original.items() if k not in ("profile", "headless")}, "timing": timing_name})
        if op in ("extract_table", "extract_list", "extract_paginated"):
            call = {k: v for k, v in original.items() if k not in ("profile", "headless", "format", "output", "filename")}
            result = browser.execute({"op": op, "args": call, "timing": timing_name})
            return self._maybe_export(op, result, original)
        if op == "open_tab":
            op, call = "open_tab", {k: original.get(k) for k in ("url", "tab_id", "worker") if original.get(k) is not None}
        elif op == "navigate":
            call = {"tab_id": original.get("tab_id"), "url": original.get("url")}
        elif op in ("click", "double_click", "right_click"):
            op = "click"
            call = {"tab_id": original.get("tab_id"), "name": original.get("name"), "scope": original.get("scope"), "double": method.endswith("double_click"), "right": method.endswith("right_click")}
        elif op == "dom_click":
            call = {"tab_id": original.get("tab_id"), "name": original.get("name"), "scope": original.get("scope")}
        elif op == "type":
            call = {"tab_id": original.get("tab_id"), "name": original.get("name"), "text": original.get("text", ""), "scope": original.get("scope")}
        elif op == "select":
            call = {"tab_id": original.get("tab_id"), "name": original.get("name"), "choice": original.get("choice") or original.get("text", ""), "scope": original.get("scope")}
        elif op == "scroll":
            call = {"tab_id": original.get("tab_id"), "distance_px": original.get("distance_px", 500)}
        elif op == "press":
            call = {"tab_id": original.get("tab_id"), "keys": original.get("keys")}
        elif op == "read":
            call = {"tab_id": original.get("tab_id")}
        elif op == "diagnose":
            call = {"tab_id": original.get("tab_id")}
        elif op == "verify":
            result = browser.verify(str(original.get("tab_id") or ""), original.get("expect") or {})
            verified = bool(result.get("verified"))
            return {"ok": verified, "state": self._state(verified), **result}
        elif op == "parallel":
            ops = original.get("ops") or []
            if not isinstance(ops, list) or not ops:
                raise ActionError("bad_request", "Parallel browser work needs a non-empty list of operations.")
            if timing_name != "normal":
                ops = [{**item, "timing": timing_name} if isinstance(item, dict) else item for item in ops]
            results = browser.run_parallel(ops, int(original.get("max_concurrency") or 4), timeout=float(original.get("timeout") or 150))
            return {"ok": all(r.get("ok") for r in results), "results": results}
        elif op == "list_tabs":
            return {"ok": True, "tabs": browser.list_tabs(original.get("group"), original.get("window"))}
        elif op == "close_tab":
            return {"ok": True, **browser.close_tab(str(original.get("tab_id") or ""))}
        else:
            # Ops with a direct pass-through shape (hover, drag, check, upload, canvas_click,
            # windows/groups/history/bookmarks/zoom/downloads, watch_*, network, locate, leases).
            call = {k: v for k, v in original.items() if k not in ("profile", "headless")}
            if op not in ("open_window", "hover", "drag", "check", "upload", "canvas_click", "tab_group", "history", "bookmarks", "zoom", "downloads", "claim_tab", "release_tab", "watch_add", "watch_list", "watch_remove", "network", "locate"):
                raise ActionError("unknown_action", f"Unknown browser action: {method}")
            return browser.execute({"op": op, "args": call, "timing": timing_name})
        if original.get("worker") is not None and call.get("worker") is None:
            call["worker"] = original.get("worker")
        return browser.execute({"op": op, "args": call, "timing": timing_name})

    def _maybe_export(self, op: str, result: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        fmt = str(args.get("format") or args.get("output") or "rows").strip().lower()
        if fmt in ("", "rows", "json"):
            return result
        if fmt not in ("csv", "xlsx"):
            raise ActionError("bad_request", "format must be rows, csv or xlsx.")
        from .tables import export_path, validate_rows, write_csv, write_xlsx

        try:
            if op == "extract_list":
                rows = validate_rows([[item] for item in (result.get("items") or [])])
                stem = str(args.get("filename") or args.get("list") or "list")
            else:
                rows = validate_rows(result.get("rows") or [])
                stem = str(args.get("filename") or result.get("table") or op)
        except ValueError as exc:
            raise ActionError("too_large", str(exc)) from exc
        path = export_path(self.home, stem, fmt)
        if fmt == "csv":
            write_csv(path, rows)
        else:
            write_xlsx(path, rows)
        out = dict(result)
        out["file"] = str(path)
        out["format"] = fmt
        out["exported_rows"] = len(rows)
        return out

    def _vision_available(self) -> bool:
        if not callable(self.vision_lookup):
            return False
        try:
            return bool(self.vision_lookup())
        except Exception:
            return False

    def _target_plan(self, browser: HumanBrowser, args: dict[str, Any]) -> dict[str, Any]:
        from .targeting import build_plan

        tab_id = str(args.get("tab_id") or "")
        if not tab_id.strip():
            raise ActionError("bad_request", "target_plan needs args.tab_id.")
        name = str(args.get("name") or "")
        probe = browser.execute({"op": "probe", "args": {"tab_id": tab_id, "name": name, "scope": args.get("scope"), "worker": args.get("worker")}})
        try:
            host = (urllib.parse.urlsplit(str(probe.get("url") or "")).hostname or "").lower()
        except ValueError:
            host = ""
        api = None
        api_reason = ""
        hint = args.get("api")
        if self.api_lookup is not None:
            try:
                api = self.api_lookup(host, hint)
            except Exception as exc:
                api = None
                api_reason = f"The API check failed: {type(exc).__name__}."
        if api is None and not api_reason:
            if isinstance(hint, dict) and hint.get("connector"):
                api_reason = f"The API connector '{hint.get('connector')}' is not connected or does not offer that action."
            elif hint:
                api_reason = "The API hint is not valid."
            else:
                api_reason = "No connected API connector applies to this site."
        skill = None
        if self.skill_lookup is not None:
            try:
                skill = self.skill_lookup(host, name)
            except Exception:
                skill = None
        plan = build_plan(
            host=host, name=name, challenge=probe.get("challenge"), dom=probe.get("dom"),
            network=probe.get("network"), api=api, api_reason=api_reason, skill=skill,
            fallback_point=args.get("fallback_point"),
            vision=bool(self.enabled("A2")) and self._vision_available(),
        )
        return {"ok": True, "method": "browser.target_plan", "tab_id": tab_id, "url": probe.get("url"), "title": probe.get("title"), **plan}

    # ---------- local tools (A4-A7) ----------
    def _terminal_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        op = method.split(".", 1)[1]
        if op not in TERMINAL_OPS:
            raise ActionError("unknown_action", f"Unknown terminal action: {method}")
        self._require_feature("A4")
        from ..terminal import TerminalError

        manager = self.terminals()
        try:
            if op == "start":
                return manager.start(args.get("session"), args.get("cwd"), args.get("shell"))
            if op == "run":
                return manager.run(args.get("session"), args.get("command"), args.get("timeout_s", 30))
            if op == "read":
                return manager.read(args.get("session"))
            if op == "list":
                return manager.list()
            return manager.stop(args.get("session"))
        except TerminalError as exc:
            raise ActionError(exc.code, exc.message) from exc

    def _file_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        op = method.split(".", 1)[1]
        if op not in FILE_OPS:
            raise ActionError("unknown_action", f"Unknown file action: {method}")
        self._require_feature(FILE_OP_FEATURES.get(op, "A5"))
        from .. import files
        from ..files import FileActionError

        try:
            if op == "read":
                return files.read_file(args.get("path"), args.get("start_line"), args.get("end_line"))
            if op == "write":
                return files.write_file(args.get("path"), args.get("content", ""), append=bool(args.get("append", False)), make_dirs=bool(args.get("make_dirs", False)))
            if op == "edit":
                return files.edit_lines(args.get("path"), args.get("start_line"), args.get("end_line"), args.get("content", ""))
            if op == "copy":
                return files.copy_path(args.get("source"), args.get("dest"), overwrite=bool(args.get("overwrite", False)))
            if op == "move":
                return files.move_path(args.get("source"), args.get("dest"), overwrite=bool(args.get("overwrite", False)))
            if op == "rename":
                return files.rename_path(args.get("path"), args.get("name"))
            if op == "delete":
                return files.delete_path(args.get("path"), recycle=bool(args.get("recycle", True)))
            if op == "list":
                return files.list_dir(args.get("path"), args.get("pattern"))
            return files.search_files(args.get("root"), args.get("name"), args.get("text"), args.get("max_results", 50))
        except FileActionError as exc:
            raise ActionError(exc.code, exc.message) from exc

    def _office_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        app = method.split(".", 1)[1]
        if app not in OFFICE_APPS:
            raise ActionError("unknown_action", f"Unknown office action: {method}. Use one of: {', '.join(OFFICE_APPS)}.")
        self._require_feature("A7")
        from ..office import OfficeError

        try:
            return self.office().run(app, args.get("action"), args)
        except OfficeError as exc:
            raise ActionError(exc.code, exc.message) from exc

    # ---------- desktop dispatch ----------
    def _target_hwnd(self, args: dict[str, Any], d: WindowsDesktopDriver) -> int:
        if args.get("hwnd") not in (None, ""):
            try:
                return int(args["hwnd"])
            except (TypeError, ValueError) as exc:
                raise DesktopError("bad_request", "hwnd must be an integer.") from exc
        needle = str(args.get("window_title_contains") or args.get("dialog_title_contains") or "").strip().lower()
        if needle:
            for window in d.list_windows(include_untitled=True):
                if needle in str(window.get("title") or "").lower():
                    self._guard_check(window, "desktop.target")
                    return int(window["hwnd"])
            raise DesktopError("window_not_found", f"No visible window title contains '{needle}'.")
        hwnd = int(d.foreground().get("hwnd") or 0)
        if not hwnd:
            raise DesktopError("no_window", "There is no foreground window.")
        return hwnd

    def _invoke_control(self, d: WindowsDesktopDriver, hwnd: int, name: str, role: str | None, index: int) -> tuple[str, dict[str, Any]]:
        from .uia import UiaError

        client = self.uia()
        try:
            result = client.invoke(hwnd, name, role, index)
        except UiaError as exc:
            raise DesktopError(exc.code, exc.message) from exc
        done = result.get("done") or "none"
        info = result.get("info") or {}
        if done != "none":
            return done, info
        bounds = info.get("bounds")
        if not isinstance(bounds, dict) or not bounds.get("width") or not bounds.get("height"):
            raise DesktopError("cannot_invoke", "The control has no invoke action and no clickable bounds.")
        cx = float(bounds["x"]) + float(bounds["width"]) / 2.0
        cy = float(bounds["y"]) + float(bounds["height"]) / 2.0
        gx, gy = pixel_to_grid(d.bounds(), cx, cy)
        # K13: prefer a background click (no mouse move, no focus change) when the switch is on.
        if self.enabled("K13"):
            from .background import BackgroundError

            try:
                self.background().click(hwnd, gx, gy)
                return "bg_click", info
            except BackgroundError:
                pass  # window messages did not work here; fall back to the physical click below
        d.click_grid(gx, gy)
        return "click", info

    def _check_target_window(self, d: WindowsDesktopDriver, hwnd: int, method: str) -> None:
        """H6: refuse a target window that matches the excluded-app list."""
        try:
            windows = d.list_windows(include_untitled=True)
        except Exception:
            windows = []
        for window in windows:
            if int(window.get("hwnd") or 0) == int(hwnd):
                self._guard_check(window, method)
                return

    def _desktop_background(self, op: str, args: dict[str, Any], d: WindowsDesktopDriver, method: str) -> dict[str, Any]:
        """K13: act on a window through background messages; the mouse and focus stay with the user."""
        from .background import BackgroundError
        from .uia import UiaError

        hwnd = self._target_hwnd(args, d)
        self._check_target_window(d, hwnd, method)
        bg = self.background()
        text = args.get("text")
        try:
            if op == "bg_click":
                x, y = float(args.get("x", 500)), float(args.get("y", 500))
                res = bg.click(hwnd, x, y, button=str(args.get("button") or "left"), double=bool(args.get("double") or args.get("clicks") == 2))
                target = f"{x:g},{y:g}"
            elif op == "bg_scroll":
                x, y = float(args.get("x", 500)), float(args.get("y", 500))
                notches = int(args.get("notches", args.get("dy", 3)))
                res = bg.scroll(hwnd, x, y, notches)
                target = f"{x:g},{y:g}"
            elif op == "bg_key":
                key = str(args.get("key") or args.get("keys") or "")
                has_point = args.get("x") is not None and args.get("y") is not None
                res = bg.key(hwnd, key, float(args["x"]) if has_point else None, float(args["y"]) if has_point else None)
                target = key
            elif str(args.get("name") or "").strip():
                if not isinstance(text, str):
                    raise DesktopError("bad_request", "bg_type needs args.text as a string.")
                name = str(args.get("name")).strip()
                try:
                    index = int(args.get("index", 0))
                except (TypeError, ValueError) as exc:
                    raise DesktopError("bad_request", "index must be an integer.") from exc
                try:
                    info = self.uia().set_value(hwnd, name, text, args.get("role"), index)
                except UiaError as exc:
                    raise DesktopError(exc.code, exc.message) from exc
                res = {"dispatch": "uia_value", "verified": True, "value": info.get("value"), "chars": len(text)}
                target = name
            else:
                if not isinstance(text, str):
                    raise DesktopError("bad_request", "bg_type needs args.text as a string.")
                x, y = float(args.get("x", 500)), float(args.get("y", 500))
                res = bg.type(hwnd, x, y, text)
                target = f"{x:g},{y:g}"
        except BackgroundError as exc:
            raise DesktopError(exc.code, exc.message) from exc
        out: dict[str, Any] = {"ok": True, "method": method, "target": target, "hwnd": hwnd, **res}
        if not out.get("verified"):
            out["verified"] = False
            out["read_back"] = "not checked: messages were posted to the window; confirm with desktop.uia_tree or desktop.observe"
        return out

    def _desktop_uia_type(self, d: WindowsDesktopDriver, args: dict[str, Any]) -> dict[str, Any]:
        from .uia import UiaError

        name = str(args.get("name") or "").strip()
        text = args.get("text")
        if not name:
            raise DesktopError("bad_request", "uia_type needs a target field name.")
        if not isinstance(text, str):
            raise DesktopError("bad_request", "text must be a string.")
        role = args.get("role")
        try:
            index = int(args.get("index", 0))
        except (TypeError, ValueError) as exc:
            raise DesktopError("bad_request", "index must be an integer.") from exc
        hwnd = self._target_hwnd(args, d)
        client = self.uia()
        try:
            info = client.focus(hwnd, name, role, index)
        except UiaError as exc:
            raise DesktopError(exc.code, exc.message) from exc
        total = len(text)
        d.type_text(
            text, expected_hwnd=hwnd, rhythm=bool(args.get("rhythm", True)),
            should_stop=self._stop_flag.is_set,
            progress=lambda typed, all_chars: self.emit("automation.progress", {"method": "desktop.uia_type", "target": name, "typed": typed, "total": all_chars}),
        )
        try:
            after = client.read_value(hwnd, name, role, index)
        except UiaError as exc:
            raise DesktopError("cannot_read_back", f"Typing ran, but the field value could not be read back: {exc.message}") from exc
        value = after.get("value")
        if value is None:
            raise DesktopError("cannot_read_back", "Typing ran, but this field does not report its value, so it cannot be confirmed.")
        actual = str(value).replace("\r\n", "\n")
        expected = text.replace("\r\n", "\n")
        if actual != expected and actual.rstrip("\n") != expected:
            raise DesktopError("typed_value_mismatch", "The text read back from the field does not match what was typed.")
        return {"ok": True, "method": "desktop.uia_type", "target": name, "role": info.get("role"), "typed": total, "verified": True, "hwnd": hwnd}

    def _desktop_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        op = method.split(".", 1)[1]
        if op not in DESKTOP_OPS:
            raise ActionError("unknown_action", f"Unknown desktop action: {method}")
        feature = DESKTOP_OP_FEATURES.get(op)
        if feature and not self._feature(feature):
            raise ActionError("feature_disabled", f"The {feature} feature switch is off.")
        d = self.desktop()
        if op in BG_OPS:
            return self._desktop_background(op, args, d, method)
        if op == "focus":
            self._guard_check({"title": str(args.get("title_contains") or "")}, method)
        elif op in ("click", "double_click", "right_click", "move", "scroll", "press", "type", "uia_type", "uia_invoke", "dialog_answer", "screenshot"):
            self._guard_check(d.foreground(), method)
        if op in ("click", "double_click", "right_click"):
            x, y = float(args.get("x", 500)), float(args.get("y", 500))
            res = d.click_grid(x, y, button="right" if op == "right_click" else "left", clicks=2 if op == "double_click" else 1)
            return {"ok": True, "method": "desktop.click", "action": op, "target": f"{x:g},{y:g}", **res}
        if op == "move":
            res = d.move_grid(float(args.get("x", 500)), float(args.get("y", 500)))
            return {"ok": True, "method": "desktop.move", "target": f"{res['x']},{res['y']}", **res}
        if op == "scroll":
            res = d.scroll(int(args.get("dy", 3)))
            return {"ok": True, "method": "desktop.scroll", "target": "window", **res}
        if op == "press":
            res = d.press(str(args.get("keys") or ""))
            return {"ok": True, "method": "desktop.press", "target": res["keys"], **res}
        if op == "type":
            if args.get("name") not in (None, ""):
                self._require_feature("A1")
                return self._desktop_uia_type(d, args)
            res = d.type_text(
                str(args.get("text") or ""), expected_hwnd=args.get("expected_hwnd"), rhythm=bool(args.get("rhythm", True)),
                should_stop=self._stop_flag.is_set,
                progress=lambda typed, total: self.emit("automation.progress", {"method": "desktop.type", "typed": typed, "total": total}),
            )
            return {"ok": True, "method": "desktop.type", "target": "foreground window", **res}
        if op == "focus":
            res = d.focus(str(args.get("title_contains") or ""))
            return {"ok": True, "method": "desktop.focus", "target": args.get("title_contains", ""), **res}
        if op == "screenshot":
            res = d.screenshot(mask_rects=self._mask_rects(d))
            return {"ok": True, "method": "desktop.screenshot", "target": "screen", **res}
        if op == "observe":
            fg = d.foreground()
            out: dict[str, Any] = {"ok": True, "method": "desktop.observe", **fg}
            if args.get("screenshot"):
                try:
                    shot = d.screenshot(mask_rects=self._mask_rects(d))
                    out.update({"screenshot": shot["path"], "screen_size": [shot["width"], shot["height"]]})
                except Exception as exc:
                    out["screenshot_error"] = type(exc).__name__
            return out
        if op == "list_windows":
            from .windows import filter_windows, window_summary

            windows = filter_windows(d.list_windows(include_untitled=bool(args.get("include_untitled"))), args.get("title_contains"))
            return {"ok": True, "method": "desktop.list_windows", "windows": windows, "count": len(windows), "summary": "\n".join(window_summary(w) for w in windows)}
        if op == "launch":
            from .windows import WindowError, validate_launch

            try:
                spec = validate_launch(args.get("path") or args.get("app"), args.get("args"), args.get("cwd"))
            except WindowError as exc:
                raise DesktopError(exc.code, exc.message) from exc
            res = d.launch(spec["argv"], spec["cwd"])
            return {"ok": True, "method": "desktop.launch", "path": spec["path"], "args": spec["argv"][1:], "target": spec["path"], **res}
        if op == "uia_tree":
            from .uia import UiaError

            hwnd = self._target_hwnd(args, d)
            try:
                res = self.uia().tree(hwnd, args.get("max_nodes") or 200, args.get("max_depth") or 6, args.get("name_contains"))
            except UiaError as exc:
                raise DesktopError(exc.code, exc.message) from exc
            return {**res, "hwnd": hwnd}
        if op == "uia_invoke":
            name = str(args.get("name") or "").strip()
            if not name:
                raise DesktopError("bad_request", "uia_invoke needs args.name.")
            try:
                index = int(args.get("index", 0))
            except (TypeError, ValueError) as exc:
                raise DesktopError("bad_request", "index must be an integer.") from exc
            hwnd = self._target_hwnd(args, d)
            action, info = self._invoke_control(d, hwnd, name, args.get("role"), index)
            return {"ok": True, "method": "desktop.uia_invoke", "target": name, "action": action, "hwnd": hwnd, "control": {"role": info.get("role"), "name": info.get("name")}}
        if op == "uia_type":
            return self._desktop_uia_type(d, args)
        if op == "dialogs":
            from .uia import UiaError, filter_nodes

            dialogs = []
            for window in d.list_windows(include_untitled=True):
                if str(window.get("class_name") or "") != "#32770":
                    continue
                entry: dict[str, Any] = {"hwnd": window["hwnd"], "title": window.get("title") or "", "pid": window.get("pid"), "controls": []}
                if len(dialogs) < 3:
                    try:
                        tree = self.uia().tree(int(window["hwnd"]), 80, 5)
                        nodes = filter_nodes([n for n in tree.get("nodes") or [] if str(n.get("role") or "") in ("Text", "Button", "Edit", "CheckBox", "RadioButton", "ComboBox", "Window")])
                        entry["controls"] = [f"{n.get('role')}: {n.get('name')}" for n in nodes[:40] if n.get("name")]
                    except UiaError as exc:
                        entry["controls_error"] = exc.message
                dialogs.append(entry)
                if len(dialogs) >= 10:
                    break
            return {"ok": True, "method": "desktop.dialogs", "dialogs": dialogs, "count": len(dialogs)}
        if op == "dialog_answer":
            button = str(args.get("button") or "").strip()
            if not button:
                raise DesktopError("bad_request", "dialog_answer needs args.button.")
            hwnd = self._target_hwnd(args, d)
            action, info = self._invoke_control(d, hwnd, button, args.get("role") or "Button", 0)
            return {"ok": True, "method": "desktop.dialog_answer", "target": button, "action": action, "hwnd": hwnd, "control": {"role": info.get("role"), "name": info.get("name")}}
        raise ActionError("unknown_action", f"Unknown desktop action: {method}")


def platform_summary() -> dict[str, Any]:
    return {
        "os": os.name,
        "desktop_driver": "built" if os.name == "nt" else "available only on Windows",
        "browser_driver": "needs Playwright + Chromium at runtime",
        "uia": "built" if os.name == "nt" else "available only on Windows",
        "terminal": "built",
        "files": "built",
        "office": "available only on Windows with Microsoft Office",
    }
