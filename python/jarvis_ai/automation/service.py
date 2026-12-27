"""Action execution and independent verification for desktop and browser control."""
from __future__ import annotations

import os
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from .browser import BrowserError, HumanBrowser
from .desktop_win import DesktopError, WindowsDesktopDriver
from .geometry import GeometryError
from .pacing import PacingTable
from .safety import InputPaused


# The one list of browser and desktop operations. Dispatch and tools.list both use it.
BROWSER_OPS = [
    "open_tab", "open_window", "navigate", "click", "double_click", "right_click", "dom_click", "hover", "drag",
    "check", "type", "select", "upload", "canvas_click", "scroll", "press", "read", "diagnose", "verify", "parallel",
    "extract_table", "extract_list", "extract_paginated", "watch_add", "watch_list", "watch_remove",
    "network", "locate", "target_plan", "list_tabs", "close_tab", "tab_group", "history", "bookmarks",
    "zoom", "downloads", "claim_tab", "release_tab",
]
DESKTOP_OPS = ["click", "double_click", "right_click", "move", "scroll", "press", "type", "focus", "screenshot", "observe"]

# Feature switch for each newer browser operation. Older operations have no entry (always on).
OP_FEATURES = {
    "open_window": "B2", "tab_group": "B2", "history": "B2", "bookmarks": "B2", "zoom": "B2", "downloads": "B2",
    "hover": "B3", "drag": "B3", "check": "B3", "upload": "B3", "canvas_click": "B3",
    "extract_table": "B4", "extract_list": "B4", "extract_paginated": "B4",
    "watch_add": "B5", "watch_list": "B5", "watch_remove": "B5",
    "network": "B6", "locate": "B6", "target_plan": "B6",
    "claim_tab": "B1", "release_tab": "B1",
}


class ActionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AutomationService:
    def __init__(self, home: Path | str, emit: Any = None, features: Any = None, api_lookup: Any = None, skill_lookup: Any = None):
        self.home = Path(home)
        self.emit = emit or (lambda _n, _d: None)
        self._lock = threading.Lock()
        self._desktop: WindowsDesktopDriver | None = None
        self._browsers: dict[str, HumanBrowser] = {}
        self._pacing: PacingTable | None = None
        self.api_lookup = api_lookup
        self.skill_lookup = skill_lookup
        if features is not None:
            self._feature = features
        else:
            from ..features import FeatureStore

            snapshot = FeatureStore(self.home).load()
            self._feature = lambda fid: bool(snapshot.get(fid, False))

    def enabled(self, feature_id: str) -> bool:
        return bool(self._feature(feature_id))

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

    def browser(self, profile: str = "default", headless: bool = False) -> HumanBrowser:
        profile = "".join(ch for ch in (profile or "default") if ch.isalnum() or ch in "-_") or "default"
        with self._lock:
            if profile not in self._browsers:
                if self._pacing is None:
                    self._pacing = PacingTable(self.home)
                self._browsers[profile] = HumanBrowser(
                    self.home / "browser-profiles" / profile, headless=headless,
                    features=self._feature, emit=self.emit, pacing=self._pacing,
                )
            return self._browsers[profile]

    def execute(self, method: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        try:
            if method.startswith("browser."):
                return self._browser_action(method, args)
            if method.startswith("desktop."):
                return self._desktop_action(method, args)
            raise ActionError("unknown_action", f"Unknown action method: {method}")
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
                        shot = d.screenshot()
                        evidence["screenshot"] = shot.get("path")
                        evidence["screen_size"] = [shot.get("width"), shot.get("height")]
                    except Exception as exc:
                        checks.append({"name": "screenshot", "ok": False, "detail": type(exc).__name__})
                        verified = False
                return {"verified": verified, "state": self._state(verified), "method": "desktop.observe", "checks": checks, "evidence": evidence}
            raise ActionError("unknown_action", f"Cannot verify method: {method}")
        except ActionError:
            raise
        except (BrowserError, DesktopError, InputPaused, GeometryError) as exc:
            raise ActionError(getattr(exc, "code", "verify_failed"), getattr(exc, "message", str(exc))) from exc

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
        if op == "target_plan":
            return self._target_plan(browser, original)
        if op in ("extract_table", "extract_list", "extract_paginated"):
            call = {k: v for k, v in original.items() if k not in ("profile", "headless", "format", "output", "filename")}
            result = browser.execute({"op": op, "args": call})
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
            return browser.execute({"op": op, "args": call})
        if original.get("worker") is not None and call.get("worker") is None:
            call["worker"] = original.get("worker")
        return browser.execute({"op": op, "args": call})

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
            fallback_point=args.get("fallback_point"), vision=False,
        )
        return {"ok": True, "method": "browser.target_plan", "tab_id": tab_id, "url": probe.get("url"), "title": probe.get("title"), **plan}

    # ---------- desktop dispatch ----------
    def _desktop_action(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        op = method.split(".", 1)[1]
        if op not in DESKTOP_OPS:
            raise ActionError("unknown_action", f"Unknown desktop action: {method}")
        d = self.desktop()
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
            res = d.type_text(str(args.get("text") or ""), expected_hwnd=args.get("expected_hwnd"), rhythm=bool(args.get("rhythm", True)))
            return {"ok": True, "method": "desktop.type", "target": "foreground window", **res}
        if op == "focus":
            res = d.focus(str(args.get("title_contains") or ""))
            return {"ok": True, "method": "desktop.focus", "target": args.get("title_contains", ""), **res}
        if op == "screenshot":
            res = d.screenshot()
            return {"ok": True, "method": "desktop.screenshot", "target": "screen", **res}
        if op == "observe":
            fg = d.foreground()
            out: dict[str, Any] = {"ok": True, "method": "desktop.observe", **fg}
            if args.get("screenshot"):
                try:
                    shot = d.screenshot()
                    out.update({"screenshot": shot["path"], "screen_size": [shot["width"], shot["height"]]})
                except Exception as exc:
                    out["screenshot_error"] = type(exc).__name__
            return out
        raise ActionError("unknown_action", f"Unknown desktop action: {method}")


def platform_summary() -> dict[str, Any]:
    return {"os": os.name, "desktop_driver": "built" if os.name == "nt" else "available only on Windows", "browser_driver": "needs Playwright + Chromium at runtime"}
