"""K11: self-health scan. Checks real local state — data files, connectors,
saved skills, vault, migration and free disk — and lists concrete fixes. It
never changes anything by itself (`applied` is always empty)."""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_DATA_FILES = (
    "features.json", "providers.json", "quota_state.json", "privacy.json", "skills.json", "fixes.json",
    "hardware_rules.json", "schedules.json", "business.json", "meetings.json", "inbox_drafts.json",
    "companion.json", "task_metrics.json", "checkpoints.json", "benchmarks.json",
    "privacy_guard.json", "lock.json",
)


def _check(area: str, check_id: str, status: str, detail: str, fix: str = "") -> dict[str, Any]:
    return {"area": area, "id": check_id, "status": status, "detail": detail[:400], "fix": fix[:400]}


def _flatten_tools(data: Any) -> set[str]:
    names: set[str] = set()
    if not isinstance(data, dict):
        return names
    for value in data.values():
        if isinstance(value, list):
            names.update(str(v).strip().lower() for v in value if str(v).strip())
        elif isinstance(value, dict):
            for inner in value.values():
                if isinstance(inner, list):
                    names.update(str(v).strip().lower() for v in inner if str(v).strip())
    names.update({"skill.run", "skill.record", "skill.list", "memory.remember", "memory.forget"})
    return names


def scan(dispatch: Callable[[str, dict[str, Any]], Any], home: Path | str, clock: Callable[[], float] | None = None) -> dict[str, Any]:
    home = Path(home)
    clock = clock or (lambda: datetime.now().timestamp())
    checks: list[dict[str, Any]] = []

    def safe(method: str, params: dict[str, Any] | None = None) -> tuple[Any, str]:
        try:
            return dispatch(method, params or {}), ""
        except Exception as exc:
            return None, str(getattr(exc, "message", "") or getattr(exc, "code", "") or type(exc).__name__)

    # 1. Data files: every existing JSON file in the home must parse.
    for name in _DATA_FILES:
        path = home / name
        if not path.exists():
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
            checks.append(_check("data", f"file:{name}", "ok", f"{name} is valid JSON."))
        except (OSError, ValueError) as exc:
            checks.append(_check(
                "data", f"file:{name}", "fail", f"{name} cannot be read as JSON ({type(exc).__name__}).",
                f"Copy {name} to a safe place, then rename it to {name}.corrupt and let JARVIS rebuild it. The scan does not change the file.",
            ))
    leftovers = sorted(p.name for p in home.glob("*.corrupt-*")) if home.exists() else []
    if leftovers:
        checks.append(_check(
            "data", "damaged_files", "info", f"{len(leftovers)} damaged file(s) were set aside: {', '.join(leftovers[:5])}.",
            "Review the damaged copies, then delete them when you no longer need them.",
        ))

    # 2. Feature switches.
    features, error = safe("features.get")
    if error or not isinstance(features, dict) or not isinstance(features.get("features"), dict):
        checks.append(_check("config", "features", "fail", "Feature switches could not be read: " + (error or "no data"),
                             "Check features.json; the app rewrites missing defaults on the next start."))
        feature_map: dict[str, bool] = {}
    else:
        feature_map = {str(k): bool(v) for k, v in features["features"].items()}
        on = sum(1 for v in feature_map.values() if v)
        checks.append(_check("config", "features", "ok", f"{on} of {len(feature_map)} switches are on."))

    # 3. Vault.
    vault, error = safe("vault.status")
    if not error and isinstance(vault, dict):
        if vault.get("error"):
            checks.append(_check("security", "vault", "fail", "Vault reported an error: " + str(vault.get("error")),
                                 "Open Models and re-enter provider keys, or restore the backup of the secrets store."))
        else:
            checks.append(_check("security", "vault", "ok", "Secret vault has no reported error."))

    # 4. Migrations.
    migrations, error = safe("migrations.status")
    if not error and isinstance(migrations, dict):
        if migrations.get("error"):
            checks.append(_check("data", "migrations", "fail", "Data migration was not applied: " + str(migrations.get("error")),
                                 "Fix the reported data file; JARVIS keeps the old data until a migration succeeds."))
        else:
            state = migrations.get("state") or {}
            checks.append(_check("data", "migrations", "ok", f"Data version {state.get('version', 0)} (target {state.get('target', 0)})."))

    # 5. Connectors.
    listed, error = safe("connectors.list")
    if not error and isinstance(listed, list):
        ready = [c for c in listed if isinstance(c, dict) and c.get("state") == "ready"]
        checks.append(_check("connectors", "ready", "ok", f"{len(ready)} connector(s) are ready."))
        for c in listed:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "?")
            state = str(c.get("state") or "")
            name = str(c.get("name") or cid)
            detail = str(c.get("detail") or c.get("last_error") or "")
            if state in ("error", "needs_auth", "blocked"):
                checks.append(_check(
                    "connectors", f"connector:{cid}", "warn" if state != "blocked" else "fail",
                    f"{name} is {state}: {detail or 'no detail'}",
                    f"Open Connectors, select {name}, and press Reconnect ({state}). A fresh token or credential fixes a needs_auth state; a blocked page needs the user to finish on the site.",
                ))
    else:
        checks.append(_check("connectors", "list", "warn", "Connector list is not available: " + (error or "no data"),
                             "Open the Connectors view and check that the sidecar is running."))

    # 6. Saved skills: every step must name a real tool.
    skills, error = safe("skills.list")
    if not error and isinstance(skills, dict):
        tools_data, tools_error = safe("tools.list")
        known = _flatten_tools(tools_data)
        items = skills.get("skills") or []
        checks.append(_check("skills", "count", "ok", f"{len(items)} saved skill(s)."))
        for summary in items:
            if not isinstance(summary, dict) or not summary.get("name"):
                continue
            name = str(summary["name"])
            detail, detail_error = safe("skills.get", {"name": name})
            if detail_error or not isinstance(detail, dict):
                checks.append(_check("skills", f"skill:{name}", "warn", f"Skill '{name}' could not be read: {detail_error or 'no data'}",
                                     f"Open Skills and delete or re-record '{name}'."))
                continue
            steps = (detail.get("skill") or {}).get("steps") or []
            bad = []
            if not steps:
                bad.append("no steps")
            if not tools_error:
                for number, step in enumerate(steps, 1):
                    method = str((step or {}).get("method") or "").strip().lower()
                    if method not in known:
                        bad.append(f"step {number} uses unknown tool '{method or '?'}'")
            if bad:
                checks.append(_check("skills", f"skill:{name}", "warn", f"Skill '{name}' has problems: {'; '.join(bad[:4])}.",
                                     f"Open Skills and delete or re-record '{name}'; a step names a tool that this sidecar cannot run now."))
            else:
                checks.append(_check("skills", f"skill:{name}", "ok", f"Skill '{name}' has {len(steps)} valid step(s)."))
    elif error and "feature switch is off" not in error:
        checks.append(_check("skills", "list", "warn", "Saved skills are not available: " + (error or "no data"),
                             "Switch E2 on or check the sidecar."))

    # 7. Free disk space for the data home.
    try:
        base = home if home.exists() else home.parent
        usage = shutil.disk_usage(str(base if base.exists() else "/"))
        free_gb = usage.free / (1024 ** 3)
        if free_gb < 0.5:
            checks.append(_check("system", "disk", "warn", f"Only {free_gb:.2f} GB free on the JARVIS data drive.",
                                 "Free space on the drive that holds the JARVIS home folder."))
        else:
            checks.append(_check("system", "disk", "ok", f"{free_gb:.1f} GB free on the JARVIS data drive."))
    except OSError:
        checks.append(_check("system", "disk", "info", "Free disk space could not be read."))

    counts = {"ok": 0, "warn": 0, "fail": 0, "info": 0}
    for item in checks:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    fixes = [{"id": item["id"], "area": item["area"], "problem": item["detail"], "proposal": item["fix"]} for item in checks if item.get("fix")]
    stamp = datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {
        "ok": True, "scanned_at": stamp, "healthy": counts["fail"] == 0, "counts": counts,
        "checks": checks, "fixes": fixes, "applied": [],
        "note": "This scan changes nothing. Each proposal is a suggested manual fix.",
    }
