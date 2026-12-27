"""B5/B7 pure helpers: snapshot compare, safe file names and security-check text."""
from __future__ import annotations

import re

_CHALLENGE_RE = re.compile(
    r"verify (that )?you are (a )?human|confirm you'?re human|i'?m not a robot|complete the security check|"
    r"security check to continue|unusual traffic|solve the captcha|are you a robot|captcha",
    re.I,
)
_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


def challenge_kind(text: str) -> str | None:
    """Detect a security-check or CAPTCHA phrase in visible page text."""
    match = _CHALLENGE_RE.search(str(text or "")[:20000])
    return "robot_check" if match else None


def snapshot_text(text: str, limit: int = 12000) -> str:
    """Normalize page or element text for change detection."""
    return " ".join(str(text or "").split())[:limit]


def snapshot_changed(before: str, after: str) -> bool:
    return snapshot_text(before) != snapshot_text(after)


def safe_filename(name: str, fallback: str = "download", max_len: int = 80) -> str:
    """One plain file name with no folder or control characters."""
    base = str(name or "").replace("\\", "/").split("/")[-1].strip()
    base = _UNSAFE_NAME_RE.sub("_", base).strip(". ")
    if not base:
        base = fallback
    if len(base) > max_len:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            base = stem[: max(1, max_len - len(ext) - 1)] + "." + ext
        else:
            base = base[:max_len]
    return base
