"""K5: daily briefing and end-of-day report.

Everything in a briefing comes from real local routes: hardware, quota, connector
states, schedules, business records, meeting actions and benchmark history. When
a source is off or fails, the section says so; nothing is filled in."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable


class BriefingError(ValueError):
    """The briefing kind is not valid."""


class BriefingService:
    def __init__(self, dispatch: Callable[[str, dict[str, Any]], Any], clock: Callable[[], float] | None = None):
        self.dispatch = dispatch
        self.clock = clock or (lambda: datetime.now().timestamp())

    def _safe(self, method: str, params: dict[str, Any] | None = None) -> tuple[Any, str]:
        try:
            return self.dispatch(method, params or {}), ""
        except Exception as exc:  # report the real reason, never invent data
            return None, str(getattr(exc, "message", "") or getattr(exc, "code", "") or str(exc) or type(exc).__name__)

    @staticmethod
    def _fired(error: str) -> bool:
        return "feature switch is off" in error or "feature_disabled" in error

    def _feature(self, fid: str) -> bool:
        data, _ = self._safe("features.get")
        features = (data or {}).get("features") if isinstance(data, dict) else None
        return bool(features.get(fid)) if isinstance(features, dict) else False

    def get(self, kind: str = "morning") -> dict[str, Any]:
        kind = str(kind or "morning").strip().lower()
        if kind not in ("morning", "evening"):
            raise BriefingError("kind must be 'morning' (daily briefing) or 'evening' (end-of-day report).")
        now = self.clock()
        stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        sections: list[dict[str, Any]] = []

        def add(section_id: str, title: str, lines: list[str]) -> None:
            sections.append({"id": section_id, "title": title, "lines": lines or ["Nothing to report."]})

        # Hardware (I1)
        if self._feature("I1"):
            data, error = self._safe("hardware.status")
            if data and not error:
                lines: list[str] = []
                cpu = (data.get("cpu") or {}).get("percent")
                mem = (data.get("memory") or {}).get("percent")
                if cpu is not None:
                    lines.append(f"CPU load: {cpu}%")
                if mem is not None:
                    lines.append(f"Memory in use: {mem}%")
                for disk in (data.get("disks") or [])[:4]:
                    if isinstance(disk, dict) and disk.get("percent") is not None:
                        lines.append(f"Disk {disk.get('mount') or disk.get('path') or '?'}: {disk.get('percent')}% used")
                alerts = data.get("alerts") or []
                active = [a for a in alerts if isinstance(a, dict) and a.get("active", True)]
                lines.append(f"Active hardware alerts: {len(active)}")
                if active:
                    for alert in active[:5]:
                        lines.append("  - " + str(alert.get("message") or alert.get("subject") or "alert"))
                missing = [str(n) for n in (data.get("sensors", {}) or {}).get("notes", [])][:3] if isinstance(data.get("sensors"), dict) else []
                if missing:
                    lines.append("Sensor notes: " + "; ".join(missing))
                add("hardware", "Machine", lines)
            else:
                add("hardware", "Machine", ["Hardware status is not available: " + (error or "no data")])
        else:
            add("hardware", "Machine", ["Hardware monitor (I1) is switched off."])

        # Model usage (quota ledger)
        quota, error = self._safe("providers.quota")
        if not error and isinstance(quota, dict):
            rows = quota.get("quota") if isinstance(quota.get("quota"), list) else []
            requests = sum(int(r.get("requests") or 0) for r in rows if isinstance(r, dict))
            failed = sum(int(r.get("failed_requests") or 0) for r in rows if isinstance(r, dict))
            tokens = sum(int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0) for r in rows if isinstance(r, dict))
            cost = sum(float(r.get("cost_usd") or 0.0) for r in rows if isinstance(r, dict))
            total = requests + failed
            rate = f"{(requests / total * 100):.0f}%" if total else "no calls yet"
            add("usage", "Model usage today", [
                f"Requests: {requests} ok, {failed} failed (success rate {rate})",
                f"Tokens: {tokens}", f"Cost: ${cost:.4f}",
            ])
        else:
            add("usage", "Model usage today", ["Usage is not available: " + (error or "no data")])

        # Connectors
        listed, error = self._safe("connectors.list")
        if not error and isinstance(listed, list):
            ready = [c for c in listed if isinstance(c, dict) and c.get("state") == "ready"]
            trouble = [c for c in listed if isinstance(c, dict) and c.get("state") in ("error", "needs_auth", "blocked")]
            lines = [f"Connected and ready: {len(ready)}"]
            for c in trouble[:8]:
                lines.append(f"  - {c.get('name') or c.get('id')} is {c.get('state')}: {c.get('detail') or c.get('last_error') or 'no detail'}")
            add("connectors", "Connectors", lines)
        else:
            add("connectors", "Connectors", ["Connector list is not available: " + (error or "no data")])

        # Schedules (K4)
        if self._feature("K4"):
            sched, error = self._safe("scheduler.list")
            if not error and isinstance(sched, dict):
                jobs = [j for j in sched.get("jobs") or [] if isinstance(j, dict) and j.get("enabled")]
                jobs.sort(key=lambda j: float(j.get("next_run") or 0))
                lines = []
                for job in jobs[:(6 if kind == "morning" else 12)]:
                    when = job.get("time") if job.get("kind") == "daily" else f"every {job.get('every_minutes')} min"
                    lines.append(f"  - {job.get('name')} ({when})")
                add("schedule", "Scheduled jobs", lines or ["No enabled scheduled jobs."])
            else:
                add("schedule", "Scheduled jobs", ["Schedules are not available: " + (error or "no data")])

        # Business records (K7)
        if self._feature("K7"):
            summary, error = self._safe("business.summary")
            if not error and isinstance(summary, dict):
                lines = [
                    f"Open leads: {summary.get('open_leads', 0)}; follow-ups due: {summary.get('follow_ups_due', 0)}",
                    f"Unpaid invoices: {summary.get('unpaid_invoices', 0)} (${float(summary.get('unpaid_total_usd') or 0):.2f})",
                    f"Open orders: {summary.get('open_orders', 0)}",
                ]
                for follow in (summary.get("follow_ups") or [])[:5]:
                    if isinstance(follow, dict):
                        lines.append(f"  - Follow up {follow.get('name')} ({follow.get('next_follow_up')})")
                add("business", "Business", lines)
            else:
                add("business", "Business", ["Business records are not available: " + (error or "no data")])

        # Meeting action items (K9)
        if self._feature("K9"):
            actions, error = self._safe("meetings.actions", {"status": "open"})
            if not error and isinstance(actions, dict):
                items = actions.get("actions") or []
                lines = [f"Open meeting action items: {len(items)}"]
                for item in items[:8]:
                    if isinstance(item, dict):
                        owner = f" @{item.get('owner')}" if item.get("owner") else ""
                        due = f" by {item.get('due')}" if item.get("due") else ""
                        lines.append(f"  - {item.get('text')}{owner}{due}")
                add("meetings", "Meeting action items", lines)
            else:
                add("meetings", "Meeting action items", ["Meeting notes are not available: " + (error or "no data")])

        if kind == "morning":
            bench, error = self._safe("benchmark.list")
            if not error and isinstance(bench, dict) and bench.get("runs"):
                last = bench["runs"][-1]
                add("benchmark", "Last verified benchmark", [
                    f"Verified completion rate: {float(last.get('completion_rate') or 0) * 100:.0f}% ({last.get('verified', 0)}/{last.get('total', 0)}), goal {float(bench.get('goal_rate') or 0) * 100:.0f}%",
                    f"Ran at: {last.get('ran_at') or 'unknown'}",
                ])
            elif not self._feature("J6"):
                add("benchmark", "Last verified benchmark", ["Benchmark (J6) is switched off."])

        title = ("Daily briefing" if kind == "morning" else "End-of-day report") + " — " + stamp
        text_lines = [title]
        for section in sections:
            text_lines.append("")
            text_lines.append(section["title"] + ":")
            for line in section["lines"]:
                text_lines.append(("  " if line.startswith("  ") else "- ") + line.strip() if not line.startswith("  -") else line)
        return {
            "ok": True, "kind": kind, "title": title, "generated_at": stamp, "sections": sections,
            "text": "\n".join(text_lines).strip(),
        }
