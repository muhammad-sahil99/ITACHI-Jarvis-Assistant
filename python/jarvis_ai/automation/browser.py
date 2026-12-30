"""Multi-tab Chromium control with human-like motion and OpenSky-style target checks.

Playwright is an optional runtime dependency. Tests that do not launch Chromium
exercise the geometry, timing and safety helpers only.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import random
import re
import threading
import time
import urllib.parse
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .guard import safe_filename, snapshot_text
from .humanize import DEFAULT_TIMING, Timing, bezier_path, reading_delay, scroll_plan, timing_preset, typing_plan
from .pacing import MAX_WAIT_S, PacingTable
from .safety import InputPaused

LOCATOR_JS = (Path(__file__).with_name("locator.js")).read_text(encoding="utf-8")

# H5: fields that need a one-time code from the user. JARVIS never types into
# these as a model action; the code comes from the user through automation.two_factor.
_SENSITIVE_TARGET_RE = re.compile(r"pass(word|code)?|pin\b|card|cvv|cvc|secret|token|one.time|\botp\b|verification|2fa|mfa", re.I)
_TWO_FACTOR_CODE_RE = re.compile(r"^[A-Za-z0-9 -]{4,32}$")
_TWO_FACTOR_FIND_JS = """() => {
    const re = /one.time|\\botp\\b|verification code|security code|auth(entication)? code|2fa|mfa/i;
    const inputs = Array.from(document.querySelectorAll('input')).filter((el) => {
        const style = getComputedStyle(el);
        const box = el.getBoundingClientRect();
        return style.visibility !== 'hidden' && style.display !== 'none' && box.width >= 3 && box.height >= 3 && !el.disabled && !el.readOnly;
    });
    return inputs.find((el) => {
        const auto = (el.getAttribute('autocomplete') || '').toLowerCase();
        if (auto === 'one-time-code') return true;
        const text = (el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || '') + ' ' + (el.placeholder || '');
        return re.test(text);
    }) || null;
}"""


# B7: visible marks of a bot check. JARVIS never solves or bypasses them; it asks the user.
_CHALLENGE_JS = """() => {
    const vis = (el) => { try { return !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'); } catch (_) { return false; } };
    const sels = ['iframe[src*="captcha" i]', 'iframe[title*="challenge" i]', 'iframe[src*="hcaptcha"]', 'iframe[src*="recaptcha"]', 'iframe[src*="turnstile"]', '[class*="captcha" i]', '[id*="captcha" i]', '[data-sitekey]'];
    for (const sel of sels) { if (Array.from(document.querySelectorAll(sel)).some(vis)) return { kind: 'captcha', marker: sel }; }
    const text = (document.body && document.body.innerText || '').slice(0, 20000);
    if (/verify (that )?you are (a )?human|confirm you'?re human|i'?m not a robot|complete the security check|security check to continue|unusual traffic|solve the captcha|are you a robot/i.test(text)) return { kind: 'robot_check', marker: 'page text' };
    return null;
}"""

# B3: file inputs can be hidden behind a styled button, so they are found by name, not by screen position.
_UPLOAD_FIND_JS = """(name) => {
    const normalize = (s) => String(s || "").trim().replace(/\\s+/gu, " ").normalize().toLowerCase();
    const wanted = normalize(name);
    const roots = [document];
    for (let i = 0; i < roots.length && roots.length < 64; i++) {
      for (const el of roots[i].querySelectorAll("*")) { if (el.shadowRoot) roots.push(el.shadowRoot); }
    }
    const labelText = (el) => el ? (el.innerText || el.textContent || "") : "";
    for (const r of roots) {
      for (const el of r.querySelectorAll('input[type=file]')) {
        const ref = el.getAttribute("aria-labelledby");
        let label = el.getAttribute("aria-label") || "";
        if (!label && ref) label = ref.split(/\\s+/).map((id) => labelText(document.getElementById(id))).join(" ");
        if (!label && el.labels && el.labels.length) label = Array.from(el.labels, labelText).join(" ");
        if (!label) label = el.name || el.id || "";
        if (normalize(label) === wanted) return el;
      }
    }
    return null;
}"""

# B3: canvas apps have no DOM controls. The click point is a pixel offset on one visible canvas.
_CANVAS_FIND_JS = """(name) => {
    const normalize = (s) => String(s || "").trim().replace(/\\s+/gu, " ").normalize().toLowerCase();
    const all = Array.from(document.querySelectorAll("canvas")).filter((el) => {
      const box = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      return box.width >= 3 && box.height >= 3 && style.visibility !== "hidden" && style.display !== "none";
    });
    let target;
    if (name) {
      const wanted = normalize(name);
      const named = all.filter((el) => normalize(el.getAttribute("aria-label") || el.getAttribute("title") || el.id || "") === wanted ||
        (el.labels && Array.from(el.labels, (l) => l.innerText || l.textContent || "").some((t) => normalize(t) === wanted)));
      if (named.length !== 1) return { error: named.length ? "ambiguous" : "missing" };
      target = named[0];
    } else {
      if (all.length !== 1) return { error: all.length ? "ambiguous" : "missing" };
      target = all[0];
    }
    const box = target.getBoundingClientRect();
    return { x: box.x, y: box.y, width: box.width, height: box.height };
}"""

# B4: one table's rows, with a caption or aria name. Nested tables are skipped.
_TABLE_FIND_JS = """(wanted) => {
    const normalize = (s) => String(s || "").trim().replace(/\\s+/gu, " ");
    const key = (s) => normalize(s).toLowerCase();
    const visible = (el) => { try { return !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden" && getComputedStyle(el).display !== "none"); } catch (_) { return false; } };
    const nameOf = (t) => {
      const aria = t.getAttribute("aria-label");
      if (aria) return aria;
      const cap = t.querySelector("caption");
      if (cap) return cap.innerText || cap.textContent || "";
      const ref = t.getAttribute("aria-labelledby");
      if (ref) return ref.split(/\\s+/).map((id) => { const e = document.getElementById(id); return e ? (e.innerText || e.textContent || "") : ""; }).join(" ");
      return "";
    };
    const tables = Array.from(document.querySelectorAll("table")).filter(visible);
    let table;
    if (wanted.name) {
      const match = tables.filter((t) => key(nameOf(t)) === key(wanted.name));
      if (match.length !== 1) return { error: match.length ? "ambiguous" : "missing" };
      table = match[0];
    } else {
      const index = wanted.index || 0;
      if (index < 0 || index >= tables.length) return { error: "missing" };
      table = tables[index];
    }
    const rows = [];
    for (const tr of Array.from(table.querySelectorAll("tr"))) {
      if (tr.closest("table") !== table) continue;
      const cells = Array.from(tr.querySelectorAll(":scope > th, :scope > td")).map((c) => normalize(c.innerText || c.textContent || ""));
      if (!cells.length || cells.every((c) => c === "")) continue;
      if (cells.length > 50) return { error: "too_wide" };
      rows.push(cells);
      if (rows.length > 1000) return { error: "too_large" };
    }
    return { rows, name: normalize(nameOf(table)).slice(0, 120), header: table.querySelector("thead, tr th") ? 1 : 0 };
}"""

# B4: top-level visible lists and their items.
_LIST_FIND_JS = """(wanted) => {
    const normalize = (s) => String(s || "").trim().replace(/\\s+/gu, " ");
    const visible = (el) => { try { return !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden" && getComputedStyle(el).display !== "none"); } catch (_) { return false; } };
    const lists = Array.from(document.querySelectorAll("ul, ol, [role=list]")).filter((el) => visible(el) && !(el.parentElement && el.parentElement.closest("ul, ol, [role=list]")));
    let list;
    if (wanted.name) {
      const key = normalize(wanted.name).toLowerCase();
      const match = lists.filter((el) => {
        const aria = el.getAttribute("aria-label");
        const ref = el.getAttribute("aria-labelledby");
        const named = aria || (ref ? ref.split(/\\s+/).map((id) => { const e = document.getElementById(id); return e ? (e.innerText || e.textContent || "") : ""; }).join(" ") : "");
        return normalize(named).toLowerCase() === key;
      });
      if (match.length !== 1) return { error: match.length ? "ambiguous" : "missing" };
      list = match[0];
    } else {
      const index = wanted.index || 0;
      if (index < 0 || index >= lists.length) return { error: "missing" };
      list = lists[index];
    }
    const items = Array.from(list.querySelectorAll(":scope > li, :scope > [role=listitem]"))
      .map((li) => normalize(li.innerText || li.textContent || "")).filter(Boolean);
    if (items.length > 500) return { error: "too_large" };
    return { items };
}"""


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


_TAB_OPS = {
    "navigate", "click", "dom_click", "hover", "drag", "check", "type", "select", "upload",
    "canvas_click", "scroll", "press", "read", "diagnose", "extract_table",
    "extract_list", "extract_paginated", "watch_add", "network", "probe", "locate", "close_tab",
    "tab_group", "history", "zoom", "screenshot",
}


class BrowserError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_two_factor_code(code: Any) -> str:
    """Check a user-supplied one-time code. The code never appears in an error."""
    if not isinstance(code, str):
        raise BrowserError("bad_code", "Enter the one-time code from your authenticator app.")
    clean = code.strip()
    if not _TWO_FACTOR_CODE_RE.match(clean):
        raise BrowserError("bad_code", "Enter the one-time code from your authenticator app.")
    return clean


def checked_url(raw: str) -> str:
    """Only ordinary web pages. No file:, javascript:, data: or credentials in the URL."""
    if not isinstance(raw, str) or len(raw) > 8192 or not raw.strip():
        raise BrowserError("bad_url", "Enter a web address.")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise BrowserError("bad_url", "The address contains spaces or control characters.")
    try:
        parsed = urllib.parse.urlsplit(raw.strip())
    except ValueError as exc:
        raise BrowserError("bad_url", "That web address is not valid.") from exc
    if parsed.scheme.lower() not in ("http", "https"):
        raise BrowserError("bad_url", "Only http and https addresses are allowed.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise BrowserError("bad_url", "The address must name a site and must not contain a login.")
    return raw.strip()


class _Control:
    def __init__(self, session: Any, oid: str):
        self.session = session
        self.oid = oid

    async def _call(self, fn: str, *args: Any, by_value: bool = True) -> Any:
        answer = await self.session.send("Runtime.callFunctionOn", {
            "objectId": self.oid,
            "functionDeclaration": fn,
            "arguments": [{"value": a} for a in args],
            "returnByValue": by_value,
            "awaitPromise": True,
        })
        if answer.get("exceptionDetails"):
            raise BrowserError("page_error", "The page rejected the target check.")
        return (answer.get("result") or {}).get("value")

    async def ready(self) -> dict[str, Any] | None:
        return await self._call("async function () { return await this.ready(); }")

    async def current(self) -> bool:
        return bool(await self._call("function () { return this.current(); }"))

    async def commit(self, text: str | None = None) -> Any:
        return await self._call("function (text, until) { return this.commit(text, until); }", text, int(time.time() * 1000) + 500)

    async def read(self) -> Any:
        return await self._call("function () { return this.read(); }")

    async def release(self) -> None:
        try:
            await self._call("function () { this.release(); }")
        except Exception:
            pass


@dataclass
class Tab:
    id: str
    page: Any
    lock: asyncio.Lock
    owner: str | None = None
    lease_until: float = 0.0
    group: str | None = None
    window: str = "main"


class HumanBrowser:
    """One persistent Chromium profile. Every tab has its own lock and can run in parallel."""

    LEASE_TTL_S = 900.0

    def __init__(self, profile_dir: Path | str, headless: bool = False, timing: Timing = DEFAULT_TIMING, seed: int | None = None, max_tabs: int = 12,
                 features: Callable[[str], bool] | None = None, emit: Callable[[str, Any], None] | None = None, pacing: PacingTable | None = None,
                 should_stop: Callable[[], bool] | None = None):
        self.profile_dir = Path(profile_dir)
        self.headless = headless
        self._timing_default = timing
        # Per-operation timing override; each async task gets its own value.
        self._timing_override: ContextVar[Timing | None] = ContextVar(f"jarvis_timing_{id(self)}", default=None)
        self.max_tabs = max_tabs
        self._feature = features or (lambda _fid: True)
        self._emit = emit or (lambda _name, _data: None)
        self._pacing = pacing or PacingTable()
        self._should_stop = should_stop or (lambda: False)
        self._rng = random.Random(seed) if seed is not None else random.SystemRandom()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._pw: Any = None
        self._ctx: Any = None
        self._tabs: dict[str, Tab] = {}
        self._sessions: dict[str, Any] = {}
        self._last_mouse: dict[str, tuple[float, float]] = {}
        self._network: dict[str, collections.deque[dict[str, Any]]] = {}
        self._watchers: dict[str, dict[str, Any]] = {}
        self._watch_counter = 0
        self._downloads: list[dict[str, Any]] = []
        self._download_tasks: set[Any] = set()
        self._window_counter = 0
        self._counter = 0
        self._started = False
        self._closing = False

    @property
    def timing(self) -> Timing:
        override = self._timing_override.get()
        return override if override is not None else self._timing_default

    @timing.setter
    def timing(self, value: Timing) -> None:
        self._timing_default = value

    @contextlib.contextmanager
    def _timing_scope(self, value: Any):
        """Apply a timing preset ('normal' or 'fast') for one operation only."""
        if not value:
            yield
            return
        try:
            preset = timing_preset(value)
        except ValueError as exc:
            raise BrowserError("bad_request", str(exc)) from exc
        token = self._timing_override.set(preset)
        try:
            yield
        finally:
            self._timing_override.reset(token)

    def tab_host(self, tab_id: str) -> str:
        """Host of the page open in this tab, or '' when the tab is unknown."""
        tab = self._tabs.get(tab_id)
        return _host_of(tab.page.url) if tab is not None else ""

    # ---------- event loop thread ----------
    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def _ensure_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._thread_main, name="jarvis-browser", daemon=True)
        self._thread.start()
        for _ in range(200):
            if self._loop:
                return
            time.sleep(0.01)
        raise BrowserError("browser_start", "The browser event loop did not start.")

    def _submit(self, coro: Any, timeout: float = 90.0) -> Any:
        self._ensure_loop()
        assert self._loop is not None
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def _require(self) -> None:
        if not self._started:
            self._submit(self._start(), timeout=90.0)

    async def _start(self) -> None:
        if self._started:
            return
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise BrowserError("not_installed", "Browser control needs Playwright. Run the installer or: pip install playwright && playwright install chromium") from exc
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        downloads_dir = self.profile_dir / "Downloads"
        downloads_dir.mkdir(parents=True, exist_ok=True)
        launch_args = [
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
        ]
        extra_args = os.environ.get("JARVIS_CHROMIUM_ARGS", "").split()
        if extra_args:
            launch_args.extend(extra_args)
        launch: dict[str, Any] = {
            "headless": self.headless,
            "viewport": {"width": 1440, "height": 900},
            "accept_downloads": bool(self._feature("B2")),
            "downloads_path": str(downloads_dir),
            "args": launch_args,
        }
        # Optional path to a Chromium build chosen by the user (for example a packaged copy).
        executable = os.environ.get("JARVIS_CHROMIUM_PATH", "").strip()
        if executable:
            launch["executable_path"] = executable
        try:
            self._pw = await async_playwright().start()
            self._ctx = await self._pw.chromium.launch_persistent_context(str(self.profile_dir), **launch)
        except Exception as exc:
            await self._shutdown()
            raise BrowserError("browser_start", f"Chromium could not start: {type(exc).__name__}. Run the installer or install Chromium for Playwright.") from exc
        self._ctx.on("page", self._on_new_page)
        self._started = True
        # A fresh persistent context can open with one blank tab.
        for page in list(self._ctx.pages):
            self._register(page)

    def _on_new_page(self, page: Any) -> None:
        # Popups and target=_blank pages join the same managed tab pool.
        if self._closing:
            return
        try:
            self._register(page)
        except Exception:
            pass

    def _register(self, page: Any) -> str:
        for tab in self._tabs.values():
            if tab.page is page:
                return tab.id
        if len(self._tabs) >= self.max_tabs:
            raise BrowserError("too_many_tabs", f"The browser already has {self.max_tabs} tabs. Close one first.")
        self._counter += 1
        tid = f"tab-{self._counter}"
        self._tabs[tid] = Tab(tid, page, asyncio.Lock())
        page.on("close", lambda *_args, _tid=tid: self._forget(_tid))
        if self._feature("B2"):
            page.on("download", lambda download, _tid=tid: self._on_download(_tid, download))
        if self._feature("B6") or self._feature("B7"):
            page.on("response", lambda response, _tid=tid: self._on_response(_tid, response))
        return tid

    def _forget(self, tab_id: str) -> None:
        self._tabs.pop(tab_id, None)
        self._sessions.pop(tab_id, None)
        self._last_mouse.pop(tab_id, None)
        self._network.pop(tab_id, None)
        for wid, watcher in list(self._watchers.items()):
            if watcher.get("tab_id") == tab_id:
                self._drop_watcher(wid)

    def _drop_watcher(self, wid: str) -> None:
        watcher = self._watchers.pop(wid, None)
        task = watcher.get("task") if watcher else None
        if task is not None and not task.done():
            task.cancel()

    # ---------- B2/B6/B7 event listeners ----------
    def _on_download(self, tab_id: str, download: Any) -> None:
        try:
            task = asyncio.ensure_future(self._save_download(tab_id, download))
            self._download_tasks.add(task)
            task.add_done_callback(self._download_tasks.discard)
        except Exception:
            pass

    async def _save_download(self, tab_id: str, download: Any) -> None:
        try:
            name = safe_filename(str(getattr(download, "suggested_filename", "") or ""), "download")
            folder = self.profile_dir / "Downloads"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            n = 2
            while target.exists():
                stem, dot, ext = name.rpartition(".")
                target = folder / (f"{stem} ({n}).{ext}" if dot else f"{name} ({n})")
                n += 1
            await download.save_as(str(target))
            self._downloads.append({"name": target.name, "path": str(target), "tab_id": tab_id, "at": time.time()})
            if len(self._downloads) > 50:
                del self._downloads[:-50]
            self._emit("browser.download", {"name": target.name, "tab_id": tab_id})
        except Exception:
            pass

    def _on_response(self, tab_id: str, response: Any) -> None:
        try:
            request = response.request
            parsed = urllib.parse.urlsplit(response.url or "")
            if parsed.scheme not in ("http", "https"):
                return
            host = (parsed.hostname or "").lower()
            status = int(response.status)
            entry = {
                "method": str(request.method or "GET").upper(), "host": host,
                "path": (parsed.path or "/")[:300], "status": status,
                "type": str(request.resource_type or ""), "at": round(time.time(), 3),
            }
            if self._feature("B6"):
                entries = self._network.setdefault(tab_id, collections.deque(maxlen=200))
                entries.append(entry)
            if self._feature("B7") and status in (429, 503) and host:
                retry_after = ""
                try:
                    retry_after = (response.headers or {}).get("retry-after", "")
                except Exception:
                    retry_after = ""
                self._pacing.note_response(host, status, retry_after, time.time())
        except Exception:
            pass

    def _reset_tab_state(self, tab_id: str) -> None:
        self._forget(tab_id)

    def _tab(self, tab_id: str) -> Tab:
        tab = self._tabs.get(tab_id)
        if tab is None or tab.page.is_closed():
            raise BrowserError("missing_tab", f"Browser tab {tab_id} is not open.")
        return tab

    async def _shutdown(self) -> None:
        try:
            if self._ctx:
                await self._ctx.close()
        except Exception:
            pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass
        self._ctx = self._pw = None
        for wid in list(self._watchers):
            self._drop_watcher(wid)
        for task in list(self._download_tasks):
            if not task.done():
                task.cancel()
        self._download_tasks.clear()
        self._tabs.clear()
        self._sessions.clear()
        self._network.clear()

    def close(self) -> None:
        if not self._loop or not self._thread or not self._thread.is_alive():
            return
        self._closing = True
        try:
            self._submit(self._shutdown(), timeout=15.0)
        except Exception:
            pass
        if self._loop:
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5.0)
        self._started = False
        self._loop = None
        self._thread = None

    # ---------- tabs ----------
    async def _describe(self, tab: Tab) -> dict[str, Any]:
        page = tab.page
        out: dict[str, Any] = {
            "tab_id": tab.id, "url": page.url, "title": await self._title(page),
            "group": tab.group, "window": tab.window,
            "owner": tab.owner if tab.owner and tab.lease_until > time.time() else None,
        }
        if self._feature("B7"):
            challenge = await self._challenge(tab)
            if challenge:
                out["challenge"] = challenge
        return out

    @staticmethod
    async def _title(page: Any) -> str:
        try:
            return await page.title()
        except Exception:
            return ""

    # ---------- B1 leases, B7 pacing and security checks ----------
    def _check_lease(self, tab_id: str, worker: str | None) -> Tab:
        """One worker owns a tab at a time. A worker with no claim is refused while another owns it."""
        tab = self._tab(tab_id)
        if not self._feature("B1"):
            return tab
        now = time.time()
        if tab.owner and tab.lease_until <= now:
            tab.owner = None
            tab.lease_until = 0.0
        if tab.owner and tab.owner != worker:
            left = max(1, int(tab.lease_until - now))
            raise BrowserError("tab_busy", f"Tab {tab_id} belongs to worker {tab.owner} for about {left} more seconds.")
        if worker:
            tab.owner = worker
            tab.lease_until = now + self.LEASE_TTL_S
        return tab

    async def _claim_tab(self, tab_id: str, worker: Any, ttl_s: Any = None) -> dict[str, Any]:
        worker = str(worker or "").strip()
        if not worker:
            raise BrowserError("bad_request", "A worker name is required to claim a tab.")
        if len(worker) > 80 or any(ord(ch) < 32 for ch in worker):
            raise BrowserError("bad_request", "The worker name is not valid.")
        try:
            ttl = float(ttl_s) if ttl_s is not None else self.LEASE_TTL_S
        except (TypeError, ValueError):
            raise BrowserError("bad_request", "The lease time must be a number of seconds.")
        if not (30.0 <= ttl <= 3600.0):
            raise BrowserError("bad_request", "The lease time must be between 30 and 3600 seconds.")
        tab = self._tab(tab_id)
        now = time.time()
        if tab.owner and tab.lease_until > now and tab.owner != worker:
            raise BrowserError("tab_busy", f"Tab {tab_id} belongs to worker {tab.owner}.")
        tab.owner = worker
        tab.lease_until = now + ttl
        return {"ok": True, "tab_id": tab_id, "worker": worker, "lease_seconds": ttl}

    async def _release_tab(self, tab_id: str, worker: Any = None) -> dict[str, Any]:
        tab = self._tab(tab_id)
        worker = str(worker or "").strip() or None
        now = time.time()
        if tab.owner and tab.lease_until > now and worker and worker != tab.owner:
            raise BrowserError("tab_busy", f"Tab {tab_id} belongs to worker {tab.owner}.")
        tab.owner = None
        tab.lease_until = 0.0
        return {"ok": True, "tab_id": tab_id, "released": True}

    async def _pace(self, url: str) -> None:
        if not self._feature("B7"):
            return
        host = _host_of(url)
        if not host:
            return
        now = time.time()
        left = self._pacing.cooldown_left(host, now)
        if left > 0:
            raise BrowserError("rate_limited", f"{host} asked JARVIS to slow down. Wait {int(left) + 1} seconds before the next action.")
        wait = self._pacing.wait_needed(host, now)
        if wait > MAX_WAIT_S:
            raise BrowserError("rate_limited", f"{host} needs about {int(wait) + 1} seconds between actions. Wait, then try again.")
        if wait > 0:
            await asyncio.sleep(wait)
        self._pacing.note_action(host, time.time())

    async def _challenge(self, tab: Tab) -> dict[str, Any] | None:
        try:
            state = await tab.page.evaluate(_CHALLENGE_JS)
        except Exception:
            return None
        if isinstance(state, dict) and state.get("kind"):
            return {"kind": str(state["kind"])[:40], "marker": str(state.get("marker") or "")[:80]}
        return None

    async def _guard(self, tab: Tab) -> None:
        """B7: pace the site, then stop on a security check instead of acting through it."""
        self._check_stop()
        if not self._feature("B7"):
            return
        await self._pace(tab.page.url)
        state = await self._challenge(tab)
        if state:
            raise BrowserError("challenge_required", f"This page shows a security check ({state['kind']}). The user must solve it in the browser; JARVIS does not bypass it.")

    async def _open(self, url: str, tab_id: str | None = None, worker: str | None = None) -> dict[str, Any]:
        url = checked_url(url)
        if tab_id and tab_id in self._tabs:
            self._check_lease(tab_id, worker)
            return await self._navigate(tab_id, url)
        if len(self._tabs) >= self.max_tabs:
            raise BrowserError("too_many_tabs", f"The browser already has {self.max_tabs} tabs. Close one first.")
        page = await self._ctx.new_page()
        tid = self._register(page)
        tab = self._tab(tid)
        if worker and self._feature("B1"):
            tab.owner = worker
            tab.lease_until = time.time() + self.LEASE_TTL_S
        async with tab.lock:
            await self._pace(url)
            try:
                await tab.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            except Exception as exc:
                raise BrowserError("navigation", f"The page did not load ({type(exc).__name__}).") from exc
        return await self._describe(tab)

    async def _open_window(self, url: str, worker: str | None = None) -> dict[str, Any]:
        """B2: a real separate Chromium window (not a tab), in the same profile."""
        url = checked_url(url)
        if not self._feature("B2"):
            raise BrowserError("feature_disabled", "The B2 browser window feature is switched off.")
        if len(self._tabs) >= self.max_tabs:
            raise BrowserError("too_many_tabs", f"The browser already has {self.max_tabs} tabs. Close one first.")
        existing = [t for t in self._tabs.values() if not t.page.is_closed()]
        session = await self._session(existing[0]) if existing else None
        before = list(self._ctx.pages)
        new_page = None
        if session is not None:
            try:
                await session.send("Target.createTarget", {"url": "about:blank", "newWindow": True})
            except Exception:
                session = None
        if session is None:
            raise BrowserError("window_failed", "Chromium could not open a new window from this profile.")
        for _ in range(120):
            for candidate in self._ctx.pages:
                if candidate not in before:
                    new_page = candidate
                    break
            if new_page is not None:
                break
            await asyncio.sleep(0.05)
        if new_page is None:
            raise BrowserError("window_failed", "The new browser window did not open.")
        tid = self._register(new_page)
        tab = self._tab(tid)
        self._window_counter += 1
        tab.window = f"window-{self._window_counter}"
        if worker and self._feature("B1"):
            tab.owner = worker
            tab.lease_until = time.time() + self.LEASE_TTL_S
        async with tab.lock:
            await self._pace(url)
            try:
                await tab.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            except Exception as exc:
                raise BrowserError("navigation", f"The page did not load ({type(exc).__name__}).") from exc
        return await self._describe(tab)

    async def _navigate(self, tab_id: str, url: str) -> dict[str, Any]:
        url = checked_url(url)
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._pace(url)
            try:
                await tab.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            except Exception as exc:
                raise BrowserError("navigation", f"The page did not load ({type(exc).__name__}).") from exc
        return await self._describe(tab)

    async def _list_tabs(self, group: str | None = None, window: str | None = None) -> list[dict[str, Any]]:
        out = []
        for tid in list(self._tabs):
            tab = self._tabs.get(tid)
            if tab and not tab.page.is_closed():
                if group is not None and tab.group != group:
                    continue
                if window is not None and tab.window != window:
                    continue
                out.append(await self._describe(tab))
        return out

    async def _close_tab(self, tab_id: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            try:
                await tab.page.close()
            except Exception:
                pass
        self._forget(tab_id)
        return {"closed": tab_id}

    async def _tab_group(self, tab_id: str, group: Any) -> dict[str, Any]:
        tab = self._tab(tab_id)
        text = " ".join(str(group or "").split())[:40] or None
        if text and any(ord(ch) < 32 for ch in text):
            raise BrowserError("bad_request", "The tab group name is not valid.")
        tab.group = text
        return {"ok": True, "tab_id": tab_id, "group": tab.group}

    async def _history(self, tab_id: str, action: Any) -> dict[str, Any]:
        tab = self._tab(tab_id)
        action = str(action or "").strip().lower()
        if action not in ("back", "forward", "reload"):
            raise BrowserError("bad_request", "history action must be back, forward or reload.")
        async with tab.lock:
            await self._pace(tab.page.url)
            try:
                if action == "back":
                    result = await tab.page.go_back(wait_until="domcontentloaded", timeout=45_000)
                elif action == "forward":
                    result = await tab.page.go_forward(wait_until="domcontentloaded", timeout=45_000)
                else:
                    result = await tab.page.reload(wait_until="domcontentloaded", timeout=45_000)
            except Exception as exc:
                raise BrowserError("navigation", f"The page did not load ({type(exc).__name__}).") from exc
            if result is None:
                raise BrowserError("no_history", f"The tab has no {action} page.")
        info = await self._describe(tab)
        return {"ok": True, "method": f"browser.history", "action": action, **info}

    def _bookmarks_path(self) -> Path:
        return self.profile_dir / "bookmarks.json"

    def _load_bookmarks(self) -> list[dict[str, str]]:
        path = self._bookmarks_path()
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = raw.get("bookmarks") if isinstance(raw, dict) else raw
        out: list[dict[str, str]] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("url"):
                    out.append({"name": str(item.get("name") or "")[:80], "url": str(item.get("url"))[:2000]})
        return out[:200]

    def _write_bookmarks(self, items: list[dict[str, str]]) -> None:
        path = self._bookmarks_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"version": 1, "bookmarks": items}, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    async def _bookmarks(self, action: Any, name: Any = None, url: Any = None) -> dict[str, Any]:
        action = str(action or "list").strip().lower()
        items = self._load_bookmarks()
        if action == "list":
            return {"ok": True, "bookmarks": items}
        if action == "add":
            clean_url = checked_url(str(url or ""))
            label = " ".join(str(name or _host_of(clean_url) or clean_url).split())[:80]
            if not any(b["url"] == clean_url and b["name"] == label for b in items):
                items.append({"name": label, "url": clean_url})
                self._write_bookmarks(items[-200:])
            return {"ok": True, "added": label, "bookmarks": items}
        if action == "remove":
            wanted_url = str(url or "").strip()
            wanted_name = " ".join(str(name or "").split())
            kept = [b for b in items if not ((wanted_url and b["url"] == wanted_url) or (wanted_name and b["name"] == wanted_name))]
            if len(kept) == len(items):
                raise BrowserError("not_found", "No bookmark matches that name or address.")
            self._write_bookmarks(kept)
            return {"ok": True, "removed": len(items) - len(kept), "bookmarks": kept}
        raise BrowserError("bad_request", "bookmarks action must be list, add or remove.")

    async def _zoom(self, tab_id: str, level: Any) -> dict[str, Any]:
        try:
            value = float(level)
        except (TypeError, ValueError):
            raise BrowserError("bad_request", "The zoom level must be a number between 0.25 and 3.")
        if not (0.25 <= value <= 3.0):
            raise BrowserError("bad_request", "The zoom level must be between 0.25 and 3.")
        tab = self._tab(tab_id)
        async with tab.lock:
            session = await self._session(tab)
            try:
                await session.send("Emulation.setPageScaleFactor", {"pageScaleFactor": value})
            except Exception as exc:
                raise BrowserError("zoom_failed", f"The page zoom could not be set ({type(exc).__name__}).") from exc
            try:
                scale = float(await tab.page.evaluate("() => (window.visualViewport && window.visualViewport.scale) || 1"))
            except Exception:
                scale = value
            if abs(scale - value) > 0.05:
                raise BrowserError("unconfirmed", "The page did not apply the zoom level.")
        return {"ok": True, "method": "browser.zoom", "tab_id": tab_id, "level": value, "scale": scale}

    async def _list_downloads(self) -> dict[str, Any]:
        return {"ok": True, "downloads": list(self._downloads)}

    # ---------- target lookup ----------
    async def _session(self, tab: Tab) -> Any:
        session = self._sessions.get(tab.id)
        if session is None:
            session = await tab.page.context.new_cdp_session(tab.page)
            self._sessions[tab.id] = session
        return session

    @staticmethod
    def _frame_ids(tree: dict[str, Any]) -> list[str]:
        """Frame ids in the page, root first, bounded so a frame flood is refused."""
        out: list[str] = []
        stack = [tree.get("frameTree") or {}]
        while stack and len(out) < 16:
            node = stack.pop()
            frame = node.get("frame") or {}
            if frame.get("id"):
                out.append(str(frame["id"]))
            children = node.get("childFrames") or []
            stack.extend(reversed(children))
        return out

    async def _locate(self, tab: Tab, action: str, name: str, scope: str | None = None, choice: str | None = None) -> tuple[_Control, dict[str, Any]]:
        if not str(name or "").strip():
            raise BrowserError("bad_target", "A control name is required.")
        session = await self._session(tab)
        try:
            tree = await session.send("Page.getFrameTree")
        except Exception as exc:
            raise BrowserError("page_error", "The page is not ready for a target check.") from exc
        found_any = False
        for frame_id in self._frame_ids(tree):
            try:
                world = await session.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": "Jarvis controls"})
                result = await session.send("Runtime.callFunctionOn", {
                    "executionContextId": world["executionContextId"],
                    "functionDeclaration": LOCATOR_JS,
                    "arguments": [
                        {"value": action}, {"value": name}, {"value": scope}, {"value": choice if action == "select" else None},
                    ],
                    "returnByValue": False,
                })
            except BrowserError:
                raise
            except Exception:
                continue  # a cross-origin or detached frame that cannot be read; try the next one
            object_id = (result.get("result") or {}).get("objectId")
            if result.get("exceptionDetails") or not object_id:
                continue
            found_any = True
            control = _Control(session, object_id)
            info = await control.ready()
            if not info or not isinstance(info, dict):
                await control.release()
                continue
            return control, info
        if found_any:
            raise BrowserError("target_not_found", f"Could not find one stable visible control named '{name}'.")
        raise BrowserError("target_not_found", f"Could not find one visible control named '{name}'.")

    async def _find_any(self, tab: Tab, action: str, name: str, scope: str | None, choice: str | None) -> tuple[_Control | None, dict[str, Any] | None]:
        try:
            return await self._locate(tab, action, name, scope, choice)
        except BrowserError as exc:
            if exc.code == "target_not_found":
                return None, None
            raise

    async def _move(self, tab: Tab, x: float, y: float) -> None:
        start = self._last_mouse.get(tab.id)
        if start is None:
            start = (max(0.0, x - 140.0) + self._rng.uniform(-10, 10), max(0.0, y - 70.0) + self._rng.uniform(-10, 10))
        for px, py in bezier_path(start, (x, y), self._rng):
            await tab.page.mouse.move(px, py)
            await asyncio.sleep(self._rng.uniform(*self.timing.move_step_ms) / 1000.0)
        self._last_mouse[tab.id] = (x, y)

    async def _human_click(self, tab: Tab, info: dict[str, Any], button: str = "left", clicks: int = 1, control: _Control | None = None) -> None:
        x = info["x"] + info["width"] / 2.0
        y = info["y"] + info["height"] / 2.0
        await asyncio.sleep(reading_delay(self._rng, self.timing))
        await self._move(tab, x, y)
        await asyncio.sleep(self._rng.uniform(*self.timing.hover_ms) / 1000.0)
        # Last check before the press. If the page moved the control while the pointer
        # travelled, stop without clicking.
        if control is not None and not await control.current():
            raise BrowserError("changed", "The control moved or the page changed before the click. Read the page again.")
        for i in range(clicks):
            await tab.page.mouse.down(button=button)
            await asyncio.sleep(self._rng.uniform(*self.timing.press_ms) / 1000.0)
            await tab.page.mouse.up(button=button)
            if i + 1 < clicks:
                await asyncio.sleep(self._rng.uniform(55, 110) / 1000.0)

    # ---------- actions ----------
    async def _click(self, tab_id: str, name: str, scope: str | None = None, *, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            control, info = await self._locate(tab, "click", name, scope)
            try:
                # A page can move the control while the pointer travels. The click
                # helper checks the target again right before the press.
                await self._human_click(tab, info, button=button, clicks=clicks, control=control)
                await asyncio.sleep(0.12)
            finally:
                await control.release()
        return {"ok": True, "method": "browser.click", "target": name, "role": info.get("role"), "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Clicked {name}."}

    async def _move_preview(self, tab: Tab, info: dict[str, Any]) -> None:
        # Read/hover delay before the target check, without sending input yet.
        await asyncio.sleep(reading_delay(self._rng, self.timing, 0.5))

    async def _dom_click(self, tab_id: str, name: str, scope: str | None = None) -> dict[str, Any]:
        """Fallback click path: activate the checked control inside its private CDP world.

        OpenSky uses this commit path. It is useful when the physical pointer path is
        blocked by hover overlays; it is a different method from a human-style click.
        """
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            control, info = await self._locate(tab, "click", name, scope)
            try:
                result = await control.commit(None)
                if result == "unconfirmed":
                    raise BrowserError("unconfirmed", "The page did not confirm the control's new state.")
                if result is not True:
                    raise BrowserError("changed", "The control or page changed before the click.")
                await asyncio.sleep(0.1)
            finally:
                await control.release()
        return {"ok": True, "method": "browser.dom_click", "target": name, "role": info.get("role"), "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Clicked {name} in its private page world."}

    async def _has_two_factor_field(self, tab: Tab) -> bool:
        try:
            return bool(await tab.page.evaluate(f"() => {{ const find = {_TWO_FACTOR_FIND_JS}; return !!find(); }}"))
        except Exception:
            return False

    async def _type(self, tab_id: str, name: str, text: str, scope: str | None = None) -> dict[str, Any]:
        if not isinstance(text, str) or len(text) > 10_000 or any(ch in text for ch in "\x00\r"):
            raise BrowserError("bad_text", "Text is empty, too long, or contains control characters.")
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            if _SENSITIVE_TARGET_RE.search(str(name or "")) and await self._has_two_factor_field(tab):
                raise BrowserError("two_factor_required", f"This page asks for a one-time code for '{name}'. Enter it in the JARVIS prompt; it is not given to the model.")
            control, info = await self._locate(tab, "type", name, scope)
            try:
                await self._human_click(tab, info, control=control)
                await control.release()
                await asyncio.sleep(0.08)
                current = await self._active_editable(tab)
                if not current:
                    raise BrowserError("not_focused", "The field did not take keyboard focus.")
                await tab.page.keyboard.press("Control+A")
                await tab.page.keyboard.press("Backspace")
                for chunk, delay in typing_plan(text, self._rng, self.timing):
                    self._check_stop()
                    await asyncio.sleep(delay)
                    if chunk == "\n":
                        await tab.page.keyboard.press("Shift+Enter")
                    else:
                        await tab.page.keyboard.insert_text(chunk)
                await asyncio.sleep(0.1)
                value = await self._active_value(tab)
                expected = text.replace("\r\n", "\n").replace("\r", "\n")
                if value is not None and str(value).replace("\r\n", "\n") != expected:
                    raise BrowserError("unconfirmed", "The field does not contain the full text after typing.")
            finally:
                await control.release()
        return {"ok": True, "method": "browser.type", "target": name, "role": "field", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Typed into {name}."}

    async def _two_factor(self, tab_id: str, code: Any) -> dict[str, Any]:
        """Enter a one-time code the user gave directly. The code is not stored or returned."""
        clean = normalize_two_factor_code(code)
        tab = self._tab(tab_id)
        async with tab.lock:
            try:
                focused = bool(await tab.page.evaluate(f"() => {{ const find = {_TWO_FACTOR_FIND_JS}; const el = find(); if (!el) return false; el.focus(); try {{ el.select(); }} catch (_) {{}} return true; }}"))
            except Exception as exc:
                raise BrowserError("page_error", "The page could not be read for a one-time code field.") from exc
            if not focused:
                raise BrowserError("two_factor_field_missing", "No one-time code field is visible on the page.")
            await tab.page.keyboard.type(clean, delay=self._rng.uniform(55, 110))
            await asyncio.sleep(0.1)
            await tab.page.keyboard.press("Enter")
            await asyncio.sleep(0.2)
            title = await self._title(tab.page)
        return {"ok": True, "method": "browser.two_factor", "tab_id": tab_id, "url": tab.page.url, "title": title, "submitted": True, "detail": "The one-time code was submitted to the page. It is not saved."}

    @staticmethod
    async def _active_editable(tab: Tab) -> bool:
        try:
            return bool(await tab.page.evaluate("() => { const e = document.activeElement; return !!e && (e.tagName === 'INPUT' || e.tagName === 'TEXTAREA' || e.isContentEditable); }"))
        except Exception:
            return False

    @staticmethod
    async def _active_value(tab: Tab) -> str | None:
        try:
            return await tab.page.evaluate("() => { const e = document.activeElement; if (!e) return null; return e.isContentEditable ? e.innerText : (e.value ?? null); }")
        except Exception:
            return None

    async def _select(self, tab_id: str, name: str, choice: str, scope: str | None = None) -> dict[str, Any]:
        if not str(choice or "").strip():
            raise BrowserError("bad_choice", "Choose an option by its displayed name.")
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            control, info = await self._locate(tab, "select", name, scope, choice)
            try:
                result = await control.commit(choice)
                if result == "unconfirmed":
                    raise BrowserError("unconfirmed", f"Could not confirm the selection '{choice}'.")
                if result is not True:
                    raise BrowserError("changed", "The page changed before the selection.")
            finally:
                await control.release()
        return {"ok": True, "method": "browser.select", "target": name, "role": "select", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Selected {choice} in {name}."}

    async def _scroll(self, tab_id: str, distance_px: float) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            for notches in scroll_plan(distance_px, self._rng):
                await tab.page.mouse.wheel(0, notches * 100)
                await asyncio.sleep(self._rng.uniform(*self.timing.scroll_pause_ms) / 1000.0)
        return {"ok": True, "method": "browser.scroll", "target": "page", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": "Scrolled the page."}

    async def _press(self, tab_id: str, keys: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            try:
                await tab.page.keyboard.press(keys)
            except Exception as exc:
                raise BrowserError("bad_keys", "The key combination is not valid.") from exc
        return {"ok": True, "method": "browser.press", "target": keys, "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Pressed {keys}."}

    # ---------- B3 actions ----------
    async def _hover(self, tab_id: str, name: str, scope: str | None = None) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            control, info = await self._locate(tab, "click", name, scope)
            try:
                x = info["x"] + info["width"] / 2.0
                y = info["y"] + info["height"] / 2.0
                await asyncio.sleep(reading_delay(self._rng, self.timing, 0.5))
                await self._move(tab, x, y)
                await asyncio.sleep(self._rng.uniform(*self.timing.hover_ms) / 1000.0)
            finally:
                await control.release()
        return {"ok": True, "method": "browser.hover", "target": name, "role": info.get("role"), "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Moved the pointer onto {name}."}

    async def _drag(self, tab_id: str, source: str, target: str, scope: str | None = None) -> dict[str, Any]:
        if not str(source or "").strip() or not str(target or "").strip():
            raise BrowserError("bad_target", "A source and a target name are required for a drag.")
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            source_control, source_info = await self._locate(tab, "drag", source, scope)
            target_control = None
            try:
                target_control, target_info = await self._locate(tab, "drag", target, scope)
                x1 = source_info["x"] + source_info["width"] / 2.0
                y1 = source_info["y"] + source_info["height"] / 2.0
                x2 = target_info["x"] + target_info["width"] / 2.0
                y2 = target_info["y"] + target_info["height"] / 2.0
                await asyncio.sleep(reading_delay(self._rng, self.timing, 0.5))
                await self._move(tab, x1, y1)
                await asyncio.sleep(self._rng.uniform(*self.timing.hover_ms) / 1000.0)
                if not await source_control.current():
                    raise BrowserError("changed", "The drag source moved before the drag started.")
                await tab.page.mouse.down()
                try:
                    for px, py in bezier_path((x1, y1), (x2, y2), self._rng):
                        await tab.page.mouse.move(px, py)
                        await asyncio.sleep(self._rng.uniform(*self.timing.move_step_ms) / 1000.0)
                    await asyncio.sleep(self._rng.uniform(60, 140) / 1000.0)
                finally:
                    await tab.page.mouse.up()
                self._last_mouse[tab.id] = (x2, y2)
                await asyncio.sleep(0.1)
            finally:
                await source_control.release()
                if target_control is not None:
                    await target_control.release()
        return {"ok": True, "method": "browser.drag", "target": f"{source} -> {target}", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Dragged {source} onto {target}."}

    async def _check(self, tab_id: str, name: str, desired: Any = True, scope: str | None = None) -> dict[str, Any]:
        wanted = True if desired is None else desired
        if not isinstance(wanted, bool):
            raise BrowserError("bad_request", "checked must be true or false.")
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            control, info = await self._locate(tab, "click", name, scope)
            try:
                state = info.get("state")
                if not isinstance(state, bool):
                    raise BrowserError("not_checkable", f"'{name}' is not a checkbox or radio control.")
                if info.get("role") == "checkbox" and not isinstance(state, bool):
                    raise BrowserError("not_checkable", f"'{name}' does not report a checked state.")
                if state == wanted:
                    return {"ok": True, "method": "browser.check", "target": name, "checked": state, "changed": False, "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"{name} was already {'checked' if state else 'unchecked'}."}
                if state and not wanted and info.get("role") == "radio":
                    raise BrowserError("bad_request", "A radio button cannot be unchecked; choose another option.")
                result = await control.commit(None)
                if result == "unconfirmed":
                    raise BrowserError("unconfirmed", f"Could not confirm the new state of {name}.")
                if result is not True:
                    raise BrowserError("changed", "The control or page changed before the click.")
                await asyncio.sleep(0.1)
            finally:
                await control.release()
        return {"ok": True, "method": "browser.check", "target": name, "checked": wanted, "changed": True, "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"{'Checked' if wanted else 'Unchecked'} {name}."}

    async def _upload(self, tab_id: str, name: str, files: Any, scope: str | None = None) -> dict[str, Any]:
        if not str(name or "").strip():
            raise BrowserError("bad_target", "A file field name is required.")
        raw = [files] if isinstance(files, str) else files
        if not isinstance(raw, list) or not raw or len(raw) > 10:
            raise BrowserError("bad_files", "Give between 1 and 10 full file paths to upload.")
        paths: list[Path] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip() or any(ord(ch) < 32 for ch in item):
                raise BrowserError("bad_files", "A file path is not valid.")
            path = Path(item.strip()).expanduser()
            if not path.is_absolute():
                raise BrowserError("bad_files", "Give full paths for the files to upload.")
            if not path.is_file():
                raise BrowserError("bad_files", f"The file to upload does not exist: {path.name}")
            if path.stat().st_size > 200 * 1024 * 1024:
                raise BrowserError("bad_files", f"{path.name} is larger than 200 MB.")
            paths.append(path)
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            session = await self._session(tab)
            try:
                tree = await session.send("Page.getFrameTree")
            except Exception as exc:
                raise BrowserError("page_error", "The page is not ready for a file upload.") from exc
            object_id = None
            for frame_id in self._frame_ids(tree):
                try:
                    world = await session.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": "Jarvis controls"})
                    found = await session.send("Runtime.callFunctionOn", {
                        "executionContextId": world["executionContextId"], "functionDeclaration": _UPLOAD_FIND_JS,
                        "arguments": [{"value": name}], "returnByValue": False,
                    })
                except Exception:
                    continue
                candidate = (found.get("result") or {}).get("objectId")
                if not found.get("exceptionDetails") and candidate:
                    object_id = candidate
                    break
            if not object_id:
                raise BrowserError("target_not_found", f"Could not find a file field named '{name}'.")
            try:
                try:
                    await session.send("DOM.setFileInputFiles", {"files": [str(p) for p in paths], "objectId": object_id})
                except Exception as exc:
                    raise BrowserError("upload_failed", f"The files could not be attached ({type(exc).__name__}).") from exc
                readback = await session.send("Runtime.callFunctionOn", {
                    "objectId": object_id, "returnByValue": True,
                    "functionDeclaration": "function () { return Array.from(this.files || []).map(f => ({ name: f.name, size: f.size })); }",
                })
                attached = (readback.get("result") or {}).get("value")
            finally:
                try:
                    await session.send("Runtime.releaseObject", {"objectId": object_id})
                except Exception:
                    pass
            names = [p.name for p in paths]
            got = [str(item.get("name")) for item in attached] if isinstance(attached, list) else []
            if got != names:
                raise BrowserError("unconfirmed", "The file field does not list the chosen files after upload.")
            await asyncio.sleep(0.1)
        return {"ok": True, "method": "browser.upload", "target": name, "tab_id": tab.id, "files": names, "count": len(names), "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Attached {len(names)} file(s) to {name}."}

    async def _canvas_click(self, tab_id: str, x: Any, y: Any, name: str | None = None, button: str = "left") -> dict[str, Any]:
        try:
            px, py = float(x), float(y)
        except (TypeError, ValueError):
            raise BrowserError("bad_geometry", "Canvas x and y must be numbers in page pixels.")
        if px != px or py != py or px < 0 or py < 0:
            raise BrowserError("bad_geometry", "Canvas x and y must be zero or more.")
        if button not in ("left", "right"):
            raise BrowserError("bad_request", "button must be left or right.")
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            try:
                box = await tab.page.evaluate(_CANVAS_FIND_JS, name or "")
            except Exception as exc:
                raise BrowserError("page_error", "The page could not be read for a canvas.") from exc
            if not isinstance(box, dict) or box.get("error"):
                code = "ambiguous_target" if isinstance(box, dict) and box.get("error") == "ambiguous" else "target_not_found"
                raise BrowserError(code, "No single visible canvas matches. Name the canvas if there is more than one.")
            if px > float(box["width"]) or py > float(box["height"]):
                raise BrowserError("bad_geometry", f"The canvas is {int(box['width'])} by {int(box['height'])} pixels.")
            screen_x = float(box["x"]) + px
            screen_y = float(box["y"]) + py
            await asyncio.sleep(reading_delay(self._rng, self.timing, 0.5))
            await self._move(tab, screen_x, screen_y)
            await asyncio.sleep(self._rng.uniform(*self.timing.hover_ms) / 1000.0)
            await tab.page.mouse.down(button=button)
            await asyncio.sleep(self._rng.uniform(*self.timing.press_ms) / 1000.0)
            await tab.page.mouse.up(button=button)
            await asyncio.sleep(0.1)
        return {"ok": True, "method": "browser.canvas_click", "target": name or "canvas", "tab_id": tab.id, "point": {"x": px, "y": py}, "url": tab.page.url, "title": await self._title(tab.page), "detail": f"Clicked the canvas at {px:g},{py:g}."}

    # ---------- B4 tables and lists ----------
    async def _table_rows(self, tab: Tab, table: Any) -> dict[str, Any]:
        wanted: dict[str, Any] = {"name": None, "index": 0}
        if isinstance(table, str) and table.strip():
            wanted["name"] = table.strip()
        elif isinstance(table, bool) and table:
            raise BrowserError("bad_request", "table must be a name or a zero-based number.")
        elif isinstance(table, int):
            wanted["index"] = table
        elif isinstance(table, float) and table.is_integer():
            wanted["index"] = int(table)
        elif table is not None:
            raise BrowserError("bad_request", "table must be a name or a zero-based number.")
        try:
            result = await tab.page.evaluate(_TABLE_FIND_JS, wanted)
        except Exception as exc:
            raise BrowserError("page_error", "The page could not be read for tables.") from exc
        if not isinstance(result, dict):
            raise BrowserError("target_not_found", "No matching table was found on the page.")
        error = result.get("error")
        if error == "missing":
            raise BrowserError("target_not_found", "No matching table was found on the page.")
        if error == "ambiguous":
            raise BrowserError("ambiguous_target", "More than one table has that name. Use the table index instead.")
        if error == "too_wide":
            raise BrowserError("too_large", "The table is wider than 50 columns.")
        if error == "too_large":
            raise BrowserError("too_large", "The table has more than 1000 rows. Use pagination or extract fewer rows.")
        return result

    async def _extract_table(self, tab_id: str, table: Any = None) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            raw = await self._table_rows(tab, table)
        rows = raw.get("rows") or []
        return {"ok": True, "method": "browser.extract_table", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "table": raw.get("name") or "", "header": bool(raw.get("header")), "rows": rows, "row_count": len(rows)}

    async def _extract_list(self, tab_id: str, list_name: Any = None, index: Any = None) -> dict[str, Any]:
        wanted: dict[str, Any] = {"name": None, "index": 0}
        if isinstance(list_name, str) and list_name.strip():
            wanted["name"] = list_name.strip()
        if index is not None:
            if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                raise BrowserError("bad_request", "list index must be zero or more.")
            wanted["index"] = index
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._guard(tab)
            try:
                result = await tab.page.evaluate(_LIST_FIND_JS, wanted)
            except Exception as exc:
                raise BrowserError("page_error", "The page could not be read for lists.") from exc
        if not isinstance(result, dict):
            raise BrowserError("target_not_found", "No matching list was found on the page.")
        error = result.get("error")
        if error == "missing":
            raise BrowserError("target_not_found", "No matching list was found on the page.")
        if error == "ambiguous":
            raise BrowserError("ambiguous_target", "More than one list has that name. Use the list index instead.")
        if error == "too_large":
            raise BrowserError("too_large", "The list has more than 500 items.")
        items = result.get("items") or []
        return {"ok": True, "method": "browser.extract_list", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "items": items, "item_count": len(items)}

    async def _extract_paginated(self, tab_id: str, next_name: str, max_pages: Any = 10, table: Any = None, scope: str | None = None) -> dict[str, Any]:
        if not str(next_name or "").strip():
            raise BrowserError("bad_target", "The name of the next-page control is required.")
        if isinstance(max_pages, bool):
            raise BrowserError("bad_request", "max_pages must be between 1 and 50.")
        try:
            limit = int(max_pages)
        except (TypeError, ValueError):
            raise BrowserError("bad_request", "max_pages must be between 1 and 50.")
        if not (1 <= limit <= 50):
            raise BrowserError("bad_request", "max_pages must be between 1 and 50.")
        tab = self._tab(tab_id)
        merged: list[list[str]] = []
        pages = 0
        stopped = "max_pages"
        table_name = ""
        async with tab.lock:
            for page_no in range(limit):
                await self._guard(tab)
                raw = await self._table_rows(tab, table)
                rows = raw.get("rows") or []
                table_name = raw.get("name") or table_name
                if page_no == 0:
                    merged.extend(rows)
                elif rows:
                    skip = 1 if (raw.get("header") or (merged and rows[0] == merged[0])) else 0
                    merged.extend(rows[skip:])
                if len(merged) > 5000:
                    raise BrowserError("too_large", "The collected rows are more than 5000. Use a smaller max_pages.")
                pages += 1
                if page_no + 1 >= limit:
                    stopped = "max_pages"
                    break
                try:
                    control, _info = await self._locate(tab, "click", next_name, scope)
                except BrowserError as exc:
                    if exc.code == "target_not_found":
                        stopped = "no_next"
                        break
                    raise
                try:
                    result = await control.commit(None)
                    if result is not True:
                        raise BrowserError("changed", "The next-page control changed before the click.")
                finally:
                    await control.release()
                changed = False
                for _ in range(60):
                    await asyncio.sleep(0.1)
                    try:
                        now = await self._table_rows(tab, table)
                    except BrowserError:
                        continue
                    if (now.get("rows") or []) != rows:
                        changed = True
                        break
                if not changed:
                    raise BrowserError("unconfirmed", "The next page did not load after clicking the next control.")
        return {"ok": True, "method": "browser.extract_paginated", "tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "table": table_name, "rows": merged, "row_count": len(merged), "pages": pages, "stopped": stopped}

    # ---------- B5 page watcher ----------
    async def _watch_value(self, tab: Tab, selector: str | None) -> str | None:
        if selector:
            value = await tab.page.evaluate(
                "(sel) => { const el = document.querySelector(sel); if (!el) return null; const tag = el.tagName; return (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') ? (el.value ?? '') : (el.innerText ?? el.textContent ?? ''); }",
                selector,
            )
        else:
            value = await tab.page.evaluate("() => (document.body && document.body.innerText) || ''")
        return None if value is None else snapshot_text(str(value))

    async def _watch_loop(self, wid: str) -> None:
        try:
            while not self._closing and wid in self._watchers:
                watcher = self._watchers.get(wid)
                if watcher is None:
                    break
                await asyncio.sleep(watcher["interval_s"])
                watcher = self._watchers.get(wid)
                if watcher is None:
                    break
                tab = self._tabs.get(watcher["tab_id"])
                if tab is None or tab.page.is_closed():
                    self._watchers.pop(wid, None)
                    self._emit("browser.watch", {"watcher_id": wid, "label": watcher["label"], "tab_id": watcher["tab_id"], "event": "closed", "at": time.time()})
                    break
                try:
                    current = await self._watch_value(tab, watcher["selector"])
                except Exception:
                    continue
                if current is None:
                    continue
                if current != watcher["last"]:
                    previous = watcher["last"]
                    watcher["last"] = current
                    watcher["changes"] += 1
                    self._emit("browser.watch", {
                        "watcher_id": wid, "label": watcher["label"], "tab_id": watcher["tab_id"], "event": "changed",
                        "previous": previous[:500], "current": current[:500], "url": tab.page.url,
                        "title": await self._title(tab.page), "at": time.time(),
                    })
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _watch_add(self, tab_id: str, selector: Any = None, label: Any = None, interval_s: Any = None) -> dict[str, Any]:
        clean_selector = str(selector or "").strip() or None
        if clean_selector is not None and (len(clean_selector) > 300 or any(ord(ch) < 32 for ch in clean_selector)):
            raise BrowserError("bad_request", "The selector is not valid.")
        clean_label = " ".join(str(label or "page").split())[:80] or "page"
        if isinstance(interval_s, bool):
            raise BrowserError("bad_request", "interval_s must be between 1 and 3600 seconds.")
        try:
            interval = 15.0 if interval_s is None else float(interval_s)
        except (TypeError, ValueError):
            raise BrowserError("bad_request", "interval_s must be between 1 and 3600 seconds.")
        if not (1.0 <= interval <= 3600.0):
            raise BrowserError("bad_request", "interval_s must be between 1 and 3600 seconds.")
        tab = self._tab(tab_id)
        async with tab.lock:
            try:
                initial = await self._watch_value(tab, clean_selector)
            except Exception as exc:
                raise BrowserError("page_error", "The page could not be read for watching.") from exc
            if initial is None:
                raise BrowserError("target_not_found", "Nothing on the page matches that selector.")
            self._watch_counter += 1
            wid = f"watch-{self._watch_counter}"
            watcher = {"watcher_id": wid, "tab_id": tab_id, "selector": clean_selector, "label": clean_label, "interval_s": interval, "last": initial, "changes": 0, "created": time.time(), "task": None}
            self._watchers[wid] = watcher
            watcher["task"] = asyncio.ensure_future(self._watch_loop(wid))
        return {"ok": True, "method": "browser.watch_add", "watcher_id": wid, "tab_id": tab_id, "label": clean_label,"selector": clean_selector, "interval_s": interval, "initial": initial[:500]}

    async def _watch_list(self) -> dict[str, Any]:
        return {"ok": True, "watchers": [
            {"watcher_id": w["watcher_id"], "tab_id": w["tab_id"], "label": w["label"], "selector": w["selector"], "interval_s": w["interval_s"], "changes": w["changes"]}
            for w in list(self._watchers.values())
        ]}

    async def _watch_remove(self, watcher_id: str) -> dict[str, Any]:
        wid = str(watcher_id or "").strip()
        if wid not in self._watchers:
            raise BrowserError("not_found", f"No page watcher has id {wid or '(none)'}.")
        self._drop_watcher(wid)
        return {"ok": True, "removed": wid}

    # ---------- B6 target probe and network list ----------
    async def _probe(self, tab_id: str, name: str, scope: str | None = None) -> dict[str, Any]:
        if not str(name or "").strip():
            raise BrowserError("bad_target", "A control name is required.")
        tab = self._tab(tab_id)
        async with tab.lock:
            challenge = await self._challenge(tab) if self._feature("B7") else None
            dom = None
            if not challenge:
                try:
                    control, info = await self._locate(tab, "click", name, scope)
                    try:
                        state = info.get("state")
                        dom = {"role": info.get("role"), "x": round(info["x"] + info["width"] / 2.0, 1), "y": round(info["y"] + info["height"] / 2.0, 1), "width": info["width"], "height": info["height"]}
                        if isinstance(state, (bool, int, float)) or state is None:
                            dom["state"] = state
                    finally:
                        await control.release()
                except BrowserError:
                    dom = None
            entries = list(self._network.get(tab.id) or [])
            words = [w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", str(name or ""))][:4]
            matches = [e for e in entries if e.get("type") in ("xhr", "fetch", "document") and (not words or any(w in (str(e.get("path") or "") + " " + str(e.get("host") or "")).lower() for w in words))][-10:]
            return {"tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "challenge": challenge, "dom": dom, "network": matches}

    async def _network_list(self, tab_id: str, pattern: str | None = None, limit: Any = 50) -> dict[str, Any]:
        tab = self._tab(tab_id)
        try:
            count = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            raise BrowserError("bad_request", "limit must be between 1 and 200.")
        entries = list(self._network.get(tab.id) or [])
        needle = str(pattern or "").strip().lower()
        if needle:
            entries = [e for e in entries if needle in (str(e.get("host") or "") + str(e.get("path") or "")).lower()]
        return {"ok": True, "method": "browser.network", "tab_id": tab.id, "requests": entries[-count:], "count": min(len(entries), count)}

    async def _read(self, tab_id: str) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            snap = await self._page_text(tab)
            if self._feature("B7"):
                challenge = await self._challenge(tab)
                if challenge:
                    snap["challenge"] = challenge
            return snap

    async def _diagnose(self, tab_id: str) -> dict[str, Any]:
        """Read visible state flags used by browser-session connectors. Read-only."""
        tab = self._tab(tab_id)
        async with tab.lock:
            snap = await self._page_text(tab)
            js = """() => {
                const vis = (el) => !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden');
                const any = (sel) => Array.from(document.querySelectorAll(sel)).some(vis);
                const aria = (re) => Array.from(document.querySelectorAll('[aria-label]')).some(el => vis(el) && re.test(el.getAttribute('aria-label') || ''));
                const text = (document.body && document.body.innerText || '').slice(0, 30000);
                const popups = Array.from(document.querySelectorAll('[role=dialog], [role=alertdialog], dialog[open]')).filter(vis).map(el => (el.innerText || '').slice(0, 800));
                return {
                    online: navigator.onLine,
                    readyState: document.readyState,
                    hasQr: any('[data-testid="qrcode"]') || any('canvas[aria-label*="Scan" i]') || /scan this qr|link with phone number/i.test(text),
                    hasChatList: any('[data-testid="chat-list"]') || any('[aria-label="Chat list"]') || any('[aria-label*="Chat list" i]'),
                    hasSearch: any('input[aria-label*="Search" i]') || any('[data-testid="chat-list-search"]'),
                    hasMessageBox: any('[contenteditable="true"][data-tab]') || any('[aria-label="Type a message"]') || any('[aria-placeholder*="message" i]'),
                    hasIncomingCall: aria(/accept call|decline call/i) || /incoming (video |voice )?call|is calling you/i.test(text),
                    hasOngoingCall: aria(/end call|hang up|mute microphone|unmute microphone/i) || /ongoing call/i.test(text),
                    hasLoginPrompt: /log in|logged out|link a device|scan this qr|use whatsapp on your phone/i.test(text),
                    popups,
                    href: location.href,
                    title: document.title,
                };
            }"""
            try:
                flags = await tab.page.evaluate(js)
            except Exception:
                flags = {}
            flags["challenge"] = await self._challenge(tab) if self._feature("B7") else None
        return {**snap, "flags": flags}

    async def _page_text(self, tab: Tab) -> dict[str, Any]:
        try:
            text = await tab.page.inner_text("body", timeout=5000)
            links = await tab.page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).slice(0, 80).map(a => ({text: (a.innerText || '').trim().slice(0, 120), href: a.href})).filter(x => /^https?:/.test(x.href))")
            # Same-origin iframes and open shadow roots are part of what the user sees.
            try:
                shadow = await tab.page.evaluate("() => { const parts = []; for (const el of Array.from(document.querySelectorAll('*')).slice(0, 4000)) { if (el.shadowRoot) parts.push(el.shadowRoot.innerText || el.shadowRoot.textContent || ''); } return parts.join(' '); }")
                if shadow and str(shadow).strip():
                    text = str(text) + " " + str(shadow)
            except Exception:
                pass
            for frame in tab.page.frames[1:8]:
                try:
                    piece = await frame.inner_text("body", timeout=2000)
                except Exception:
                    piece = ""
                if piece and str(piece).strip():
                    text = str(text) + " " + str(piece)
        except Exception:
            text, links = "", []
        return {"tab_id": tab.id, "url": tab.page.url, "title": await self._title(tab.page), "text": " ".join(str(text).split())[:12000], "links": links}

    async def _verify(self, tab_id: str, expect: dict[str, Any] | None, worker: str | None = None) -> dict[str, Any]:
        tab = self._tab(tab_id)
        async with tab.lock:
            snap = await self._page_text(tab)
        expect = expect or {}
        checks: list[dict[str, Any]] = []
        text = snap.get("text", "")
        url = snap.get("url", "")
        title = snap.get("title", "")
        if expect.get("url_contains"):
            needle = str(expect["url_contains"])
            checks.append({"name": "url_contains", "ok": needle in url, "detail": needle})
        if expect.get("title_contains"):
            needle = str(expect["title_contains"])
            checks.append({"name": "title_contains", "ok": needle.lower() in title.lower(), "detail": needle})
        for needle in (expect.get("text_contains") or []):
            needle = " ".join(str(needle).split())
            checks.append({"name": "text_contains", "ok": needle.lower() in text.lower(), "detail": needle[:120]})
        for needle in (expect.get("text_absent") or []):
            needle = " ".join(str(needle).split())
            checks.append({"name": "text_absent", "ok": needle.lower() not in text.lower(), "detail": needle[:120]})
        if not checks:
            checks.append({"name": "page_open", "ok": bool(url and url != "about:blank"), "detail": url})
        verified = all(c["ok"] for c in checks)
        return {"verified": verified, "state": "verified" if verified else "failed", "method": "browser.observe", "checks": checks, "evidence": {"url": url, "title": title, "text_excerpt": text[:500]}}

    async def _run_parallel(self, ops: list[dict[str, Any]], max_concurrency: int = 4) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(max(1, min(8, int(max_concurrency))))
        order = list(ops)

        async def one(op: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                try:
                    with self._timing_scope(op.get("timing")):
                        return {"ok": True, "result": await self._dispatch(op)}
                except BrowserError as exc:
                    return {"ok": False, "error": {"code": exc.code, "message": exc.message}}

        return await asyncio.gather(*(one(op) for op in order))

    def _check_stop(self) -> None:
        if self._should_stop():
            raise BrowserError("stopped", "JARVIS was stopped by the user.")

    async def _screenshot(self, tab_id: str) -> dict[str, Any]:
        """A2: save a PNG of the visible tab for vision input."""
        tab = self._tab(tab_id)
        async with tab.lock:
            await self._pace(tab.page.url)
            folder = self.profile_dir.parent.parent / "screens"
            folder.mkdir(parents=True, exist_ok=True)
            safe = "".join(ch for ch in tab_id if ch.isalnum() or ch in "-_") or "tab"
            target = folder / f"browser-{safe}-{int(time.time() * 1000)}.png"
            await tab.page.screenshot(path=str(target), full_page=False, type="png")
        return {"ok": True, "method": "browser.screenshot", "tab_id": tab_id, "path": str(target)}

    async def _dispatch(self, op: dict[str, Any]) -> dict[str, Any]:
        self._check_stop()
        name = str(op.get("op") or "")
        args = op.get("args") or {}
        if self._feature("B1") and name in _TAB_OPS and args.get("tab_id") is not None:
            self._check_lease(str(args["tab_id"]), args.get("worker"))
        if name == "open_tab":
            return await self._open(args.get("url"), args.get("tab_id"), args.get("worker"))
        if name == "open_window":
            return await self._open_window(args["url"], args.get("worker"))
        if name == "navigate":
            return await self._navigate(args["tab_id"], args["url"])
        if name == "read":
            return await self._read(args["tab_id"])
        if name == "click":
            if args.get("double"):
                return await self._click(args["tab_id"], args["name"], args.get("scope"), clicks=2)
            return await self._click(args["tab_id"], args["name"], args.get("scope"), button="right" if args.get("right") else "left")
        if name == "dom_click":
            return await self._dom_click(args["tab_id"], args["name"], args.get("scope"))
        if name == "hover":
            return await self._hover(args["tab_id"], args["name"], args.get("scope"))
        if name == "drag":
            return await self._drag(args["tab_id"], args.get("from"), args.get("to"), args.get("scope"))
        if name == "check":
            return await self._check(args["tab_id"], args["name"], args.get("checked", True), args.get("scope"))
        if name == "type":
            return await self._type(args["tab_id"], args["name"], args["text"], args.get("scope"))
        if name == "select":
            return await self._select(args["tab_id"], args["name"], args["choice"], args.get("scope"))
        if name == "upload":
            return await self._upload(args["tab_id"], args["name"], args.get("files"), args.get("scope"))
        if name == "canvas_click":
            return await self._canvas_click(args["tab_id"], args.get("x"), args.get("y"), args.get("name"), str(args.get("button") or "left").lower())
        if name == "scroll":
            return await self._scroll(args["tab_id"], float(args.get("distance_px", 500)))
        if name == "press":
            return await self._press(args["tab_id"], str(args["keys"]))
        if name == "verify":
            return await self._verify(args["tab_id"], args.get("expect"), args.get("worker"))
        if name == "diagnose":
            return await self._diagnose(args["tab_id"])
        if name == "extract_table":
            return await self._extract_table(args["tab_id"], args.get("table"))
        if name == "extract_list":
            return await self._extract_list(args["tab_id"], args.get("list"), args.get("index"))
        if name == "extract_paginated":
            return await self._extract_paginated(args["tab_id"], args.get("next"), args.get("max_pages", 10), args.get("table"), args.get("scope"))
        if name == "watch_add":
            return await self._watch_add(args["tab_id"], args.get("selector"), args.get("label"), args.get("interval_s"))
        if name == "watch_list":
            return await self._watch_list()
        if name == "watch_remove":
            return await self._watch_remove(args.get("watcher_id"))
        if name == "network":
            return await self._network_list(args["tab_id"], args.get("pattern"), args.get("limit", 50))
        if name == "locate":
            probe = await self._probe(args["tab_id"], args.get("name"), args.get("scope"))
            return {"ok": True, "method": "browser.locate", "found": bool(probe.get("dom")), **probe}
        if name == "probe":
            return {"ok": True, **await self._probe(args["tab_id"], args.get("name"), args.get("scope"))}
        if name == "list_tabs":
            return {"ok": True, "tabs": await self._list_tabs(args.get("group"), args.get("window"))}
        if name == "close_tab":
            info = await self._close_tab(args["tab_id"])
            return {"ok": True, **info}
        if name == "tab_group":
            return await self._tab_group(args["tab_id"], args.get("group"))
        if name == "history":
            return await self._history(args["tab_id"], args.get("action"))
        if name == "bookmarks":
            return await self._bookmarks(args.get("action"), args.get("name"), args.get("url"))
        if name == "zoom":
            return await self._zoom(args["tab_id"], args.get("level"))
        if name == "downloads":
            return await self._list_downloads()
        if name == "claim_tab":
            return await self._claim_tab(args["tab_id"], args.get("worker"), args.get("ttl_s"))
        if name == "release_tab":
            return await self._release_tab(args["tab_id"], args.get("worker"))
        if name == "screenshot":
            return await self._screenshot(args["tab_id"])
        raise BrowserError("unknown_op", f"Unknown browser operation: {name}")

    async def _execute(self, op: dict[str, Any]) -> dict[str, Any]:
        self._require_async_started()
        with self._timing_scope(op.get("timing")):
            return await self._dispatch(op)

    def _require_async_started(self) -> None:
        if not self._started:
            raise BrowserError("not_started", "The browser has not started.")

    def execute(self, op: dict[str, Any], timeout: float = 90.0) -> dict[str, Any]:
        self._require()
        return self._submit(self._execute(op), timeout=timeout)

    def verify(self, tab_id: str, expect: dict[str, Any] | None = None, timeout: float = 45.0, worker: str | None = None) -> dict[str, Any]:
        self._require()
        return self._submit(self._verify(tab_id, expect, worker), timeout=timeout)

    def two_factor(self, tab_id: str, code: Any, timeout: float = 60.0) -> dict[str, Any]:
        normalize_two_factor_code(code)  # reject a bad code before starting the browser
        self._require()
        return self._submit(self._two_factor(tab_id, code), timeout=timeout)

    def run_parallel(self, ops: list[dict[str, Any]], max_concurrency: int = 4, timeout: float = 150.0) -> list[dict[str, Any]]:
        self._require()
        return self._submit(self._run_parallel(ops, max_concurrency), timeout=timeout)

    def list_tabs(self, group: str | None = None, window: str | None = None) -> list[dict[str, Any]]:
        self._require()
        return self._submit(self._list_tabs(group, window))

    def close_tab(self, tab_id: str) -> dict[str, Any]:
        self._require()
        return self._submit(self._close_tab(tab_id))
