"""K3: dry-run plan. Shows what a plan would do, which sites it touches, the
risk of each step and an estimate of model calls. It never runs an action."""
from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlparse

RISKS = ("read", "write", "send", "call", "delete", "spend", "publish", "confirm")
MAX_ACTIONS = 50
_RISK_WORDS = (
    ("delete", ("delete", "remove", "clear", "trash", "recycle")),
    ("spend", ("pay", "purchase", "checkout", "charge", "buy")),
    ("call", ("call", "dial", "ring")),
    ("publish", ("publish", "post", "tweet", "upload", "share")),
    ("send", ("send", "reply", "message", "email", "forward")),
)


class PlanError(ValueError):
    """The dry-run input is not valid."""


def infer_risk(method: str, target: str = "", args: dict[str, Any] | None = None) -> str:
    text = " ".join([str(method or ""), str(target or ""), " ".join(str(k) for k in (args or {}))]).lower()
    action = str(method or "").rsplit(".", 1)[-1].lower()
    for risk, words in _RISK_WORDS:
        if any(word == action or word in action for word in words):
            return risk
    return "write"


def site_for(method: str, target: str, args: dict[str, Any]) -> str:
    prefix, _, rest = str(method or "").partition(".")
    url = str(args.get("url") or args.get("href") or "")
    if not url and str(target).lower().startswith(("http://", "https://")):
        url = str(target)
    if url:
        host = (urlparse(url).hostname or "").lower()
        if host:
            return host
    if prefix == "connector":
        cid = rest.split(".", 1)[0]
        if cid == "whatsapp":
            return "whatsapp"
        return cid
    if prefix == "browser":
        return "browser (open tab)"
    if prefix == "desktop":
        return "desktop"
    if prefix == "web":
        return "web (" + (urlparse(url).hostname or "public web") + ")"
    if prefix == "file":
        return "local files"
    if prefix == "terminal":
        return "local terminal"
    if prefix == "office":
        return "local Office"
    return "local"


def _problems(method: str, args: dict[str, Any], known: set[str], risk_ok: bool) -> list[str]:
    problems: list[str] = []
    if method not in known:
        problems.append(f"Unknown tool: {method}")
    if not risk_ok:
        problems.append("Risk must be one of: " + ", ".join(RISKS))
    prefix, _, action = method.partition(".")
    if prefix == "browser":
        if action not in ("open_tab", "open_window", "parallel", "list_tabs", "downloads") and not str(args.get("tab_id") or "").strip():
            problems.append("Missing tab_id (open a tab first)")
        if action in ("open_tab", "navigate", "open_window") and not str(args.get("url") or "").strip():
            problems.append("Missing url")
    if prefix == "connector":
        parts = action.split(".")
        if len(parts) < 2 or not parts[1]:
            problems.append("Connector action needs connector id and action")
    return problems


def dry_run(goal: Any, actions: Any, known: Iterable[str], delegations: Any = None) -> dict[str, Any]:
    """Build a plan report only. Nothing is executed and no model is called."""
    text = str(goal or "").strip()
    if not text or len(text) > 2000:
        raise PlanError("goal must be text of 1 to 2000 characters.")
    if actions is None:
        actions = []
    if not isinstance(actions, list) or len(actions) > MAX_ACTIONS:
        raise PlanError(f"actions must be a list of 0 to {MAX_ACTIONS} steps.")
    delegates = delegations if isinstance(delegations, list) else []
    known_set = {str(name).strip().lower() for name in known if str(name).strip()}
    steps: list[dict[str, Any]] = []
    sites: set[str] = set()
    risk_counts: dict[str, int] = {}
    problems_total = 0
    for index, raw in enumerate(actions):
        if not isinstance(raw, dict):
            raise PlanError("Each action must be an object.")
        method = str(raw.get("method") or "").strip().lower()
        target = str(raw.get("target") or "")
        args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
        given_risk = str(raw.get("risk") or "").strip().lower()
        risk_ok = (not given_risk) or given_risk in RISKS
        risk = given_risk if given_risk in RISKS else infer_risk(method, target, args)
        problems = _problems(method, args, known_set, risk_ok)
        problems_total += len(problems)
        site = site_for(method, target, args)
        sites.add(site)
        risk_counts[risk] = risk_counts.get(risk, 0) + 1
        steps.append({
            "index": index + 1, "method": method, "target": target[:200], "site": site, "risk": risk,
            "risk_source": "given" if given_risk in RISKS else "inferred",
            "approval_required": risk not in ("read", "write"),
            "known_tool": method in known_set, "problems": problems, "ok": not problems,
        })
    delegation_lines: list[dict[str, str]] = []
    for item in delegates[:20]:
        if isinstance(item, str):
            delegation_lines.append({"to": item[:60], "goal": ""})
        elif isinstance(item, dict):
            delegation_lines.append({"to": str(item.get("to") or "")[:60], "goal": str(item.get("goal") or item.get("title") or "")[:200]})
    # Estimate: one Chef planning turn, one turn per delegated task, one Chef summary turn.
    estimate = 1 + len(delegation_lines) + (1 if (steps or delegation_lines) else 0)
    approval_count = sum(1 for step in steps if step["approval_required"])
    warnings: list[str] = []
    if not steps and not delegation_lines:
        warnings.append("The plan has no actions and no delegations.")
    if problems_total:
        warnings.append(f"{problems_total} step problem(s) must be fixed before the plan can run.")
    if approval_count:
        warnings.append(f"{approval_count} step(s) need your approval card before they run.")
    return {
        "ok": True, "dry_run": True, "executed": False, "goal": text, "steps": steps,
        "delegations": delegation_lines, "sites": sorted(sites), "risks": risk_counts,
        "steps_needing_approval": approval_count, "blocked": problems_total > 0,
        "estimated_actions": len(steps), "estimated_model_calls": estimate,
        "estimate_note": "Estimate: one planning turn, one turn per delegated task and one summary turn. Each tool call costs no model turn.",
        "warnings": warnings,
    }
