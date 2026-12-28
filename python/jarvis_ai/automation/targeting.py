"""B6: the order in which JARVIS tries to reach a target on a web page.

API -> saved skill -> DOM -> network replay -> vision -> coordinate input -> ask the user.
Only steps that exist and apply are put in `order`; the rest are listed in
`skipped` with the reason.
"""
from __future__ import annotations

from typing import Any


def _valid_point(point: Any) -> dict[str, float] | None:
    if not isinstance(point, dict):
        return None
    try:
        x, y = float(point.get("x")), float(point.get("y"))
    except (TypeError, ValueError):
        return None
    if not (0 <= x <= 1000 and 0 <= y <= 1000):
        return None
    return {"x": x, "y": y}


def build_plan(*, host: str = "", name: str = "", challenge: dict[str, Any] | None = None, dom: dict[str, Any] | None = None,
               network: list[dict[str, Any]] | None = None, api: dict[str, Any] | None = None, api_reason: str = "",
               skill: dict[str, Any] | None = None, fallback_point: Any = None, vision: bool = False) -> dict[str, Any]:
    order: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    blocked = f"Blocked by a security check ({challenge.get('kind')}). Ask the user to solve it first." if challenge else ""

    if api:
        order.append({"step": "api", **api})
    else:
        skipped.append({"step": "api", "reason": api_reason or "No connected API action applies to this site."})

    if skill:
        order.append({"step": "skill", **skill})
    else:
        skipped.append({"step": "skill", "reason": "No saved skill matches this site and target."})

    if blocked:
        skipped.append({"step": "dom", "reason": blocked})
        skipped.append({"step": "network", "reason": blocked})
        skipped.append({"step": "vision", "reason": blocked})
        skipped.append({"step": "input", "reason": blocked})
    else:
        if dom:
            order.append({
                "step": "dom", "method": "browser.click", "alternate": "browser.dom_click",
                "role": dom.get("role"), "point": {"x": dom.get("x"), "y": dom.get("y")}, "ready": True,
            })
        else:
            skipped.append({"step": "dom", "reason": "No matching visible control found (checked same-origin iframes and open shadow DOM)."})
        if network:
            order.append({
                "step": "network", "requests": network[:10],
                "reason": "Session traffic shows API requests for this target. Prefer an official API action if one is connected.",
            })
        else:
            skipped.append({"step": "network", "reason": "No matching request was captured in this tab."})
        if vision:
            order.append({"step": "vision", "method": "ai.vision", "reason": "Save a screenshot with browser.screenshot, then send its path to ai.vision {prompt, image_path}."})
        else:
            skipped.append({"step": "vision", "reason": "Vision is off or no vision-capable model has a key. Enable A2 and add a vision model key."})
        point = _valid_point(fallback_point)
        if point:
            order.append({"step": "input", "method": "desktop.click", "point": point})
        else:
            skipped.append({"step": "input", "reason": "No fallback point was given."})

    if challenge:
        ask = "The page shows a security check. Ask the user to solve it in the browser tab, then try again. JARVIS does not bypass it."
    elif order:
        ask = "If the steps above do not work, ask the user."
    else:
        ask = "No direct method found. Ask the user what to do."
    order.append({"step": "ask", "reason": ask})
    return {"host": host, "name": name, "order": order, "skipped": skipped, "challenge": challenge or None}
