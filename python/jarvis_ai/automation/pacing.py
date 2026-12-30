"""B7: gentle per-site pacing and HTTP 429/503 backoff for the browser.

No stealth or anti-bot trick is used. JARVIS leaves a short gap between actions
on one site and stops when the site asks it to slow down. An optional
pacing.json in JARVIS_HOME can set a different gap per site:

    {"default": {"min_interval_s": 1.0}, "sites": {"example.com": {"min_interval_s": 3.0}}}
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_MIN_INTERVAL_S = 1.0
MAX_WAIT_S = 15.0
MAX_COOLDOWN_S = 300.0


def _clean_seconds(value: Any, low: float, high: float) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < low or number > high:  # NaN or out of range
        return None
    return number


def parse_retry_after(value: Any, default: float = 30.0) -> float:
    """Seconds from a Retry-After header (seconds form only), clamped to 5..300."""
    number = _clean_seconds(value, 0.0, 86_400.0)
    if number is None:
        number = default
    return max(5.0, min(MAX_COOLDOWN_S, number))


class PacingTable:
    """Minimum gap between actions per host, plus a short cooldown after 429/503."""

    def __init__(self, home: Path | str | None = None):
        self.default_min = DEFAULT_MIN_INTERVAL_S
        self.site_min: dict[str, float] = {}
        self._last: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        if home is not None:
            self._load(Path(home) / "pacing.json")

    def _load(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # a bad pacing file must not stop the browser; defaults stay
        if not isinstance(raw, dict):
            return
        default = raw.get("default")
        if isinstance(default, dict):
            value = _clean_seconds(default.get("min_interval_s"), 0.0, 120.0)
            if value is not None:
                self.default_min = value
        sites = raw.get("sites")
        if isinstance(sites, dict):
            for host, rule in sites.items():
                if not isinstance(rule, dict):
                    continue
                value = _clean_seconds(rule.get("min_interval_s"), 0.0, 120.0)
                if value is not None:
                    key = str(host).strip().lower().rstrip(".")
                    if key:
                        self.site_min[key] = value

    def min_interval(self, host: str) -> float:
        host = (host or "").lower().rstrip(".")
        best: float | None = None
        for site, value in self.site_min.items():
            if host == site or host.endswith("." + site):
                if best is None or value > best:
                    best = value
        return self.default_min if best is None else best

    def wait_needed(self, host: str, now: float) -> float:
        last = self._last.get((host or "").lower())
        if last is None:
            return 0.0
        return max(0.0, self.min_interval(host) - (now - last))

    def note_action(self, host: str, now: float) -> None:
        host = (host or "").lower()
        if host:
            self._last[host] = now

    def cooldown_left(self, host: str, now: float) -> float:
        until = self._cooldown_until.get((host or "").lower(), 0.0)
        return max(0.0, until - now)

    def allows_fast(self, host: str, now: float) -> bool:
        """Fast timing is safe only for a site with no cooldown and no stricter pace."""
        host = (host or "").lower().rstrip(".")
        if not host:
            return False
        if self.cooldown_left(host, now) > 0:
            return False
        return self.min_interval(host) <= DEFAULT_MIN_INTERVAL_S

    def note_response(self, host: str, status: int, retry_after: Any, now: float) -> float:
        """Record a 429/503 answer. Returns the cooldown seconds that now apply."""
        host = (host or "").lower()
        if not host or status not in (429, 503):
            return 0.0
        seconds = parse_retry_after(retry_after)
        until = now + seconds
        if until > self._cooldown_until.get(host, 0.0):
            self._cooldown_until[host] = until
        return seconds
