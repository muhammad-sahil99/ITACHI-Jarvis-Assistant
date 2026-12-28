"""F3: AI-opened explanation windows. A holo panel is plain data; the desktop app draws it.

The agent calls holo.show with a title, a short summary and a few points. The sidecar checks
the shape, keeps the last panels and sends a holo.show event. The sidecar cannot draw; the
WinForms app owns the window. No part of this pretends a window opened when no UI listens.
"""
from __future__ import annotations

import uuid
from typing import Any

KINDS = ("explain", "plan", "compare", "result")
MAX_POINTS = 12
_FIELDS = ("title", "summary", "points", "kind", "source")


class HoloError(ValueError):
    """A holo panel payload is not valid."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def normalize_panel(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise HoloError("A holo panel must be an object with a title and a summary or points.")
    unknown = [str(k) for k in payload if k not in _FIELDS]
    if unknown:
        raise HoloError("Unknown holo panel field(s): " + ", ".join(sorted(unknown)))
    title = _clean(payload.get("title"))[:100]
    if not title:
        raise HoloError("A holo panel needs a title.")
    summary = _clean(payload.get("summary"))[:2000]
    kind = _clean(payload.get("kind") or "explain").lower()
    if kind not in KINDS:
        raise HoloError("kind must be explain, plan, compare or result.")
    raw_points = payload.get("points") or []
    if not isinstance(raw_points, list):
        raise HoloError("points must be a list of short texts or {label, text} objects.")
    if len(raw_points) > MAX_POINTS:
        raise HoloError(f"A holo panel can show up to {MAX_POINTS} points.")
    points: list[dict[str, str]] = []
    for item in raw_points:
        if isinstance(item, dict):
            extra = [str(k) for k in item if k not in ("label", "text", "detail")]
            if extra:
                raise HoloError("Unknown point field(s): " + ", ".join(sorted(extra)))
            label = _clean(item.get("label"))[:80]
            text = _clean(item.get("text") or item.get("detail"))[:600]
            if not label and not text:
                continue
            points.append({"label": label, "text": text})
        else:
            text = _clean(item)[:600]
            if text:
                points.append({"label": "", "text": text})
    if not summary and not points:
        raise HoloError("A holo panel needs a summary or at least one point.")
    return {
        "id": "holo-" + uuid.uuid4().hex[:8],
        "title": title,
        "summary": summary,
        "points": points,
        "kind": kind,
        "source": _clean(payload.get("source") or "JARVIS")[:60],
    }


class HoloStore:
    """Keeps the most recent holo panels so an action can be read back."""

    def __init__(self, limit: int = 20):
        self.limit = limit
        self._panels: list[dict[str, Any]] = []

    def show(self, payload: Any) -> dict[str, Any]:
        panel = normalize_panel(payload)
        self._panels.append(panel)
        del self._panels[: max(0, len(self._panels) - self.limit)]
        return panel

    def list(self) -> list[dict[str, Any]]:
        return list(self._panels)

    def get(self, panel_id: str) -> dict[str, Any] | None:
        return next((p for p in self._panels if p["id"] == panel_id), None)
