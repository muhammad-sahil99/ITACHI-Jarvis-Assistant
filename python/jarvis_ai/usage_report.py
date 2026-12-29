"""K12: usage report — success rate, time per task and per-task token/cost grouping.

Provider rows come from the real quota ledger (`providers.quota` plus the
latency map in quota_state.json). Task rows come from `task_metrics.json`,
written by `usage.record_task`."""
from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

TASK_STATUSES = ("verified", "completed", "failed", "blocked", "unknown")
OK_STATUSES = ("verified", "completed")
MAX_TASKS = 500


class UsageReportError(ValueError):
    """A task metric or report input is not valid."""


def _number(value: Any, name: str, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise UsageReportError(f"{name} must be a number of 0 or more.")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise UsageReportError(f"{name} must be a number of 0 or more.") from exc
    # Timestamps are Unix epoch seconds (about 1.79e9 in 2026), so the cap is well above 1e9.
    if number < 0 or number != number or number > 10_000_000_000:
        raise UsageReportError(f"{name} must be a number from 0 to 10000000000.")
    return number


def _int(value: Any, name: str) -> int:
    number = _number(value, name)
    if number != int(number):
        raise UsageReportError(f"{name} must be a whole number of 0 or more.")
    return int(number)


class TaskMetricStore:
    VERSION = 1

    def __init__(self, home: Path | str, clock: Callable[[], float] = time.time):
        self.home = Path(home)
        self.path = self.home / "task_metrics.json"
        self.clock = clock

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageReportError("task_metrics.json could not be read as JSON.") from exc
        tasks = raw.get("tasks") if isinstance(raw, dict) else None
        if not isinstance(tasks, list):
            raise UsageReportError("task_metrics.json must hold a tasks list.")
        return [t for t in tasks if isinstance(t, dict)]

    def _save(self, tasks: list[dict[str, Any]]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="task_metrics-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, "tasks": tasks[-MAX_TASKS:]}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def record(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise UsageReportError("A task metric must be an object.")
        label = " ".join(str(payload.get("label") or "").split())
        if not label or len(label) > 200:
            raise UsageReportError("label must be text of 1 to 200 characters.")
        status = str(payload.get("status") or "unknown").strip().lower()
        if status not in TASK_STATUSES:
            raise UsageReportError("status must be one of: " + ", ".join(TASK_STATUSES))
        started = _number(payload.get("started_at"), "started_at")
        ended = _number(payload.get("ended_at"), "ended_at")
        if ended and started and ended < started:
            raise UsageReportError("ended_at must not be before started_at.")
        duration = _number(payload.get("duration_s"), "duration_s", (ended - started) if ended and started else 0.0)
        record = {
            "id": uuid.uuid4().hex[:12], "task_id": str(payload.get("task_id") or "")[:80] or uuid.uuid4().hex[:8],
            "label": label, "agent": str(payload.get("agent") or "")[:60], "status": status,
            "started_at": started, "ended_at": ended, "duration_s": round(duration, 3),
            "model_calls": _int(payload.get("model_calls"), "model_calls"),
            "input_tokens": _int(payload.get("input_tokens"), "input_tokens"),
            "output_tokens": _int(payload.get("output_tokens"), "output_tokens"),
            "cost_usd": round(_number(payload.get("cost_usd"), "cost_usd"), 6),
            "recorded_at": self.clock(),
        }
        tasks = self._load()
        tasks.append(record)
        self._save(tasks)
        return {"ok": True, "task": record}


def _latency_map(home: Path) -> dict[str, float]:
    path = home / "quota_state.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        latency = raw.get("latency") if isinstance(raw, dict) else {}
        return {str(k): float(v) for k, v in (latency or {}).items()}
    except (OSError, ValueError, TypeError):
        return {}


def report(dispatch: Callable[[str, dict[str, Any]], Any], home: Path | str, clock: Callable[[], float] | None = None) -> dict[str, Any]:
    home = Path(home)
    clock = clock or time.time
    latency = _latency_map(home)
    rows: list[dict[str, Any]] = []
    provider_error = ""
    try:
        quota = dispatch("providers.quota", {})
        raw_rows = quota.get("quota") if isinstance(quota, dict) else []
        if isinstance(raw_rows, list):
            for raw in raw_rows:
                if not isinstance(raw, dict):
                    continue
                requests = int(raw.get("requests") or 0)
                failed = int(raw.get("failed_requests") or 0)
                total = requests + failed
                key = f"{raw.get('provider_id')}\x1f{raw.get('model')}"
                rows.append({
                    "provider_id": raw.get("provider_id"), "key_id": raw.get("key_id"), "model": raw.get("model"),
                    "requests": requests, "failed_requests": failed,
                    "success_rate": round(requests / total, 4) if total else None,
                    "input_tokens": int(raw.get("input_tokens") or 0), "output_tokens": int(raw.get("output_tokens") or 0),
                    "cost_usd": round(float(raw.get("cost_usd") or 0.0), 6),
                    "avg_latency_s": round(latency[key], 3) if key in latency else None,
                })
    except Exception as exc:
        provider_error = str(getattr(exc, "message", "") or exc)[:200]
    req_total = sum(r["requests"] for r in rows)
    fail_total = sum(r["failed_requests"] for r in rows)
    calls = req_total + fail_total
    providers = {
        "rows": rows,
        "totals": {
            "requests": req_total, "failed_requests": fail_total,
            "success_rate": round(req_total / calls, 4) if calls else None,
            "input_tokens": sum(r["input_tokens"] for r in rows), "output_tokens": sum(r["output_tokens"] for r in rows),
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
        },
        "error": provider_error,
    }

    store = TaskMetricStore(home, clock)
    try:
        tasks = store._load()
    except UsageReportError as exc:
        tasks = []
        task_error = str(exc)
    else:
        task_error = ""
    tasks.sort(key=lambda t: float(t.get("recorded_at") or 0), reverse=True)
    ok_tasks = [t for t in tasks if str(t.get("status")) in OK_STATUSES]
    by_agent: dict[str, dict[str, Any]] = defaultdict(lambda: {"tasks": 0, "ok": 0, "duration_s": 0.0, "tokens": 0, "cost_usd": 0.0})
    for task in tasks:
        bucket = by_agent[str(task.get("agent") or "unassigned")]
        bucket["tasks"] += 1
        bucket["ok"] += 1 if str(task.get("status")) in OK_STATUSES else 0
        bucket["duration_s"] += float(task.get("duration_s") or 0)
        bucket["tokens"] += int(task.get("input_tokens") or 0) + int(task.get("output_tokens") or 0)
        bucket["cost_usd"] += float(task.get("cost_usd") or 0)
    agents = [
        {"agent": name, "tasks": b["tasks"], "ok": b["ok"], "success_rate": round(b["ok"] / b["tasks"], 4) if b["tasks"] else None,
         "avg_time_s": round(b["duration_s"] / b["tasks"], 3) if b["tasks"] else None,
         "tokens": b["tokens"], "cost_usd": round(b["cost_usd"], 6)}
        for name, b in sorted(by_agent.items())
    ]
    task_rows = [{
        "id": t.get("id"), "task_id": t.get("task_id"), "label": t.get("label"), "agent": t.get("agent", ""),
        "status": t.get("status"), "ok": str(t.get("status")) in OK_STATUSES, "duration_s": float(t.get("duration_s") or 0),
        "model_calls": int(t.get("model_calls") or 0),
        "tokens": int(t.get("input_tokens") or 0) + int(t.get("output_tokens") or 0),
        "input_tokens": int(t.get("input_tokens") or 0), "output_tokens": int(t.get("output_tokens") or 0),
        "cost_usd": round(float(t.get("cost_usd") or 0), 6), "recorded_at": t.get("recorded_at", 0),
    } for t in tasks]
    total_duration = sum(r["duration_s"] for r in task_rows)
    tasks_block = {
        "records": task_rows, "count": len(task_rows),
        "success_rate": round(len(ok_tasks) / len(tasks), 4) if tasks else None,
        "avg_time_s": round(total_duration / len(tasks), 3) if tasks else None,
        "total_tokens": sum(r["tokens"] for r in task_rows),
        "total_cost_usd": round(sum(r["cost_usd"] for r in task_rows), 6),
        "by_agent": agents, "error": task_error,
    }
    stamp = datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {"ok": True, "generated_at": stamp, "providers": providers, "tasks": tasks_block}
