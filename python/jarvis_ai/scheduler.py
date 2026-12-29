"""K4: scheduler and event triggers.

Jobs are saved in schedules.json. A daily job runs at a local HH:MM time; an
interval job runs every N minutes. Triggers fire when a real bridge event
(such as hardware.alert) arrives. A fired job emits `scheduler.due` with the
prompt; the desktop app hands that prompt to Chef. Nothing runs silently.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

TRIGGER_EVENTS = (
    "hardware.alert", "hardware.alert_cleared", "browser.watch", "browser.download",
    "connectors.whatsapp.call", "providers.fallback",
)
MAX_JOBS = 100
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class SchedulerError(ValueError):
    """A schedule or trigger is not valid."""


def next_run_for(kind: str, time_text: str, every_minutes: int, now: float) -> float:
    if kind == "daily":
        match = _TIME_RE.match(time_text)
        if not match:
            raise SchedulerError("time must be HH:MM in 24-hour form.")
        hour, minute = int(match.group(1)), int(match.group(2))
        local = datetime.fromtimestamp(now).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if local.timestamp() <= now:
            local += timedelta(days=1)
        return local.timestamp()
    if kind == "interval":
        if not isinstance(every_minutes, int) or isinstance(every_minutes, bool) or not 1 <= every_minutes <= 10080:
            raise SchedulerError("every_minutes must be a whole number from 1 to 10080.")
        return now + every_minutes * 60
    raise SchedulerError("kind must be 'daily' or 'interval'.")


def _clip(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


class SchedulerService:
    VERSION = 1

    def __init__(self, home: Path | str, emit: Callable[[str, Any], None] | None = None, clock: Callable[[], float] = time.time):
        self.home = Path(home)
        self.path = self.home / "schedules.json"
        self.emit = emit or (lambda _n, _d: None)
        self.clock = clock
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ---------- storage ----------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": self.VERSION, "jobs": [], "triggers": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SchedulerError("schedules.json could not be read as JSON. Fix or move the file aside.") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), list) or not isinstance(raw.get("triggers"), list):
            raise SchedulerError("schedules.json must hold jobs and triggers lists.")
        return raw

    def _save(self, data: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="schedules-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ---------- jobs ----------
    @staticmethod
    def _view_job(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": job["id"], "name": job["name"], "prompt": job["prompt"], "kind": job["kind"],
            "time": job.get("time", ""), "every_minutes": job.get("every_minutes", 0),
            "enabled": bool(job.get("enabled", True)), "next_run": job.get("next_run", 0),
            "last_run": job.get("last_run", 0), "created_at": job.get("created_at", 0),
        }

    @staticmethod
    def _view_trigger(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": item["id"], "name": item["name"], "event": item["event"], "prompt": item["prompt"],
            "enabled": bool(item.get("enabled", True)), "cooldown_s": item.get("cooldown_s", 300),
            "last_fired": item.get("last_fired", 0), "created_at": item.get("created_at", 0),
        }

    def list(self) -> dict[str, Any]:
        with self._lock:
            data = self._load()
        now = self.clock()
        return {
            "ok": True, "jobs": [self._view_job(j) for j in data["jobs"]],
            "triggers": [self._view_trigger(t) for t in data["triggers"]],
            "events": list(TRIGGER_EVENTS), "running": self._thread is not None and self._thread.is_alive(),
            "now": now,
        }

    def save_job(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise SchedulerError("A job must be an object.")
        name = _clip(payload.get("name"), 80)
        prompt = _clip(payload.get("prompt"), 2000)
        if not name:
            raise SchedulerError("A job needs a name.")
        if not prompt:
            raise SchedulerError("A job needs a prompt for Chef.")
        kind = str(payload.get("kind") or "daily").strip().lower()
        time_text = str(payload.get("time") or "").strip()
        every = payload.get("every_minutes")
        if kind == "daily" and not _TIME_RE.match(time_text):
            raise SchedulerError("time must be HH:MM in 24-hour form.")
        if kind == "interval":
            if isinstance(every, str) and every.strip().isdigit():
                every = int(every.strip())
            if not isinstance(every, int) or isinstance(every, bool) or not 1 <= every <= 10080:
                raise SchedulerError("every_minutes must be a whole number from 1 to 10080.")
        elif kind != "daily":
            raise SchedulerError("kind must be 'daily' or 'interval'.")
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SchedulerError("enabled must be true or false.")
        now = self.clock()
        next_run = next_run_for(kind, time_text, every if kind == "interval" else 0, now) if enabled else 0
        with self._lock:
            data = self._load()
            job_id = str(payload.get("id") or "").strip()
            existing = next((j for j in data["jobs"] if j.get("id") == job_id), None) if job_id else None
            if existing is None:
                if len(data["jobs"]) >= MAX_JOBS:
                    raise SchedulerError(f"schedules.json holds the maximum of {MAX_JOBS} jobs.")
                job = {"id": uuid.uuid4().hex[:12], "created_at": now, "last_run": 0}
                data["jobs"].append(job)
            else:
                job = existing
            job.update({
                "name": name, "prompt": prompt, "kind": kind, "time": time_text if kind == "daily" else "",
                "every_minutes": every if kind == "interval" else 0, "enabled": enabled, "next_run": next_run,
            })
            self._save(data)
            return {"ok": True, "job": self._view_job(job)}

    def delete_job(self, job_id: Any) -> dict[str, Any]:
        target = str(job_id or "").strip()
        with self._lock:
            data = self._load()
            found = next((j for j in data["jobs"] if j.get("id") == target), None)
            if found is None:
                raise SchedulerError(f"No job with id '{target}' was found.")
            data["jobs"] = [j for j in data["jobs"] if j.get("id") != target]
            self._save(data)
        return {"ok": True, "deleted": self._view_job(found)}

    def save_trigger(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise SchedulerError("A trigger must be an object.")
        name = _clip(payload.get("name"), 80)
        event = str(payload.get("event") or "").strip()
        prompt = _clip(payload.get("prompt"), 2000)
        if not name:
            raise SchedulerError("A trigger needs a name.")
        if event not in TRIGGER_EVENTS:
            raise SchedulerError("event must be one of: " + ", ".join(TRIGGER_EVENTS))
        if not prompt:
            raise SchedulerError("A trigger needs a prompt for Chef.")
        cooldown = payload.get("cooldown_s", 300)
        if isinstance(cooldown, str) and cooldown.strip().isdigit():
            cooldown = int(cooldown.strip())
        if not isinstance(cooldown, int) or isinstance(cooldown, bool) or not 0 <= cooldown <= 86400:
            raise SchedulerError("cooldown_s must be a whole number from 0 to 86400.")
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SchedulerError("enabled must be true or false.")
        with self._lock:
            data = self._load()
            trigger_id = str(payload.get("id") or "").strip()
            existing = next((t for t in data["triggers"] if t.get("id") == trigger_id), None) if trigger_id else None
            if existing is None:
                if len(data["triggers"]) >= MAX_JOBS:
                    raise SchedulerError(f"schedules.json holds the maximum of {MAX_JOBS} triggers.")
                item = {"id": uuid.uuid4().hex[:12], "created_at": self.clock(), "last_fired": 0}
                data["triggers"].append(item)
            else:
                item = existing
            item.update({"name": name, "event": event, "prompt": prompt, "cooldown_s": cooldown, "enabled": enabled})
            self._save(data)
            return {"ok": True, "trigger": self._view_trigger(item)}

    def delete_trigger(self, trigger_id: Any) -> dict[str, Any]:
        target = str(trigger_id or "").strip()
        with self._lock:
            data = self._load()
            found = next((t for t in data["triggers"] if t.get("id") == target), None)
            if found is None:
                raise SchedulerError(f"No trigger with id '{target}' was found.")
            data["triggers"] = [t for t in data["triggers"] if t.get("id") != target]
            self._save(data)
        return {"ok": True, "deleted": self._view_trigger(found)}

    # ---------- firing ----------
    def _fire(self, payload: dict[str, Any]) -> dict[str, Any]:
        due = {"kind": payload["kind"], "id": payload["id"], "name": payload["name"], "prompt": payload["prompt"], "fired_at": self.clock()}
        if payload.get("event"):
            due["event"] = payload["event"]
        try:
            self.emit("scheduler.due", due)
        except Exception:
            pass
        return due

    def tick(self, now: float | None = None) -> list[dict[str, Any]]:
        """Fire every job whose next_run has passed. Returns the fired items."""
        current = self.clock() if now is None else now
        fired: list[dict[str, Any]] = []
        with self._lock:
            try:
                data = self._load()
            except SchedulerError:
                return []
            changed = False
            for job in data["jobs"]:
                if not job.get("enabled", True):
                    continue
                try:
                    nxt = float(job.get("next_run") or 0)
                except (TypeError, ValueError):
                    nxt = 0
                if nxt <= 0:
                    try:
                        job["next_run"] = next_run_for(job.get("kind", "daily"), str(job.get("time") or ""), job.get("every_minutes") or 0, current)
                        changed = True
                    except SchedulerError:
                        job["enabled"] = False
                        changed = True
                    continue
                if nxt > current:
                    continue
                fired.append(self._fire({"kind": "schedule", "id": job["id"], "name": job["name"], "prompt": job["prompt"]}))
                job["last_run"] = current
                try:
                    job["next_run"] = next_run_for(job.get("kind", "daily"), str(job.get("time") or ""), job.get("every_minutes") or 0, current)
                except SchedulerError:
                    job["enabled"] = False
                    job["next_run"] = 0
                changed = True
            if changed:
                self._save(data)
        return fired

    def observe_event(self, event: str, data: Any = None) -> list[dict[str, Any]]:
        """Called for each bridge event. Matching enabled triggers fire within their cooldown."""
        name = str(event or "").strip()
        if name not in TRIGGER_EVENTS:
            return []
        now = self.clock()
        fired: list[dict[str, Any]] = []
        with self._lock:
            try:
                stored = self._load()
            except SchedulerError:
                return []
            changed = False
            for item in stored["triggers"]:
                if item.get("event") != name or not item.get("enabled", True):
                    continue
                last = float(item.get("last_fired") or 0)
                if now - last < float(item.get("cooldown_s") or 0):
                    continue
                item["last_fired"] = now
                fired.append(self._fire({"kind": "trigger", "id": item["id"], "name": item["name"], "prompt": item["prompt"], "event": name}))
                changed = True
            if changed:
                self._save(stored)
        return fired

    # ---------- loop ----------
    def start(self, interval_s: float = 15.0) -> dict[str, Any]:
        if self._thread is not None and self._thread.is_alive():
            return self.status()
        self._stop.clear()
        wait = max(1.0, min(300.0, float(interval_s or 15.0)))
        self._thread = threading.Thread(target=self._loop, args=(wait,), name="jarvis-scheduler", daemon=True)
        self._thread.start()
        return self.status()

    def _loop(self, wait: float) -> None:
        while not self._stop.wait(wait):
            try:
                self.tick()
            except Exception:
                pass

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        return self.status()

    def status(self) -> dict[str, Any]:
        return {"ok": True, "running": self._thread is not None and self._thread.is_alive()}
