"""E4 fix knowledge: when a failed action later succeeds with another method,
remember the problem and the method that fixed it. The harness reads these
hints before its method ladder and records new ones after a verified fix.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_FIXES = 200

_SECRET_RE = re.compile(r"sk-[A-Za-z0-9_\-]{16,}|AIza[A-Za-z0-9_\-]{20,}|xox[abprs]-[A-Za-z0-9\-]{10,}|gh[pousr]_[A-Za-z0-9]{20,}")


class FixError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(home: Path | str) -> Path:
    return Path(home) / "fixes.json"


def _redact(text: str) -> str:
    return _SECRET_RE.sub("[redacted secret]", text or "")


def _target_key(target: Any) -> str:
    return " ".join(str(target or "").split()).lower()[:200]


def load_fixes(home: Path | str) -> list[dict[str, Any]]:
    path = _path(home)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FixError("bad_file", "fixes.json could not be read.") from exc
    items = raw.get("fixes") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise FixError("bad_file", "fixes.json must contain a list of fixes.")
    return [item for item in items if isinstance(item, dict)]


def save_fixes(home: Path | str, fixes: list[dict[str, Any]]) -> None:
    path = _path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="fixes-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "fixes": fixes}, handle, indent=2, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _method(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or any(ord(ch) < 32 for ch in value):
        raise FixError("bad_request", f"{field} must be a method name.")
    clean = value.strip().lower()
    if clean == "skill.run":
        raise FixError("bad_request", "A fix cannot point at skill.run.")
    return clean


def record_fix(home: Path | str, method: Any, target: Any, failed_methods: Any, fix_method: Any,
               notes: str = "", details: str = "") -> dict[str, Any]:
    clean_method = _method(method, "method")
    clean_fix = _method(fix_method, "fix_method")
    if not isinstance(failed_methods, list) or not failed_methods:
        raise FixError("bad_request", "failed_methods must be a non-empty list of method names.")
    failures: list[str] = []
    for item in failed_methods[:10]:
        clean = _method(item, "failed_methods")
        if clean not in failures:
            failures.append(clean)
    raw_target = str(target or "").strip()
    if len(raw_target) > 300 or "\x00" in raw_target:
        raise FixError("bad_request", "target must be text up to 300 characters.")
    key = _target_key(raw_target)
    clean_notes = _redact(" ".join(str(notes or "").split()))[:1000]
    clean_details = _redact(" ".join(str(details or "").split()))[:400]
    fixes = load_fixes(home)
    now = _now()
    existing = next((f for f in fixes if str(f.get("method") or "").lower() == clean_method
                     and str(f.get("target_key") or "") == key and str(f.get("fix_method") or "").lower() == clean_fix), None)
    if existing is not None:
        merged = list(existing.get("failed_methods") or [])
        for item in failures:
            if item not in merged:
                merged.append(item)
        existing["failed_methods"] = merged[:10]
        existing["success_count"] = int(existing.get("success_count") or 1) + 1
        existing["updated_at"] = now
        if clean_notes:
            existing["notes"] = clean_notes
        if clean_details:
            existing["details"] = clean_details
        item = existing
    else:
        if len(fixes) >= MAX_FIXES:
            fixes.sort(key=lambda f: (int(f.get("success_count") or 0), str(f.get("updated_at") or "")))
            fixes.pop(0)
        item = {
            "id": f"fix-{len(fixes) + 1}-{now.replace(':', '').replace('-', '')}",
            "method": clean_method, "target": raw_target[:300], "target_key": key,
            "failed_methods": failures, "fix_method": clean_fix,
            "notes": clean_notes, "details": clean_details, "success_count": 1,
            "created_at": now, "updated_at": now,
        }
        fixes.append(item)
    save_fixes(home, fixes)
    return item


def find_fixes(home: Path | str, method: Any, target: Any = None) -> list[dict[str, Any]]:
    clean_method = str(method or "").strip().lower()
    need = _target_key(target)
    out = []
    for item in load_fixes(home):
        if str(item.get("method") or "").lower() != clean_method:
            continue
        key = str(item.get("target_key") or "")
        if key and need and key not in need:
            continue
        out.append(item)
    out.sort(key=lambda f: (-int(f.get("success_count") or 0), str(f.get("updated_at") or "")))
    return out


def delete_fix(home: Path | str, fix_id: Any) -> dict[str, Any] | None:
    wanted = str(fix_id or "").strip()
    fixes = load_fixes(home)
    for index, item in enumerate(fixes):
        if str(item.get("id") or "") == wanted:
            removed = fixes.pop(index)
            save_fixes(home, fixes)
            return removed
    return None
