"""K9: meeting notes and action items.

Notes are saved in `meetings.json`. Action items come from explicit lines in the
notes (`TODO:`, `ACTION:`, `AI:`, `- [ ]`) and may carry `@owner` and
`by YYYY-MM-DD`. Nothing is guessed from free prose."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

_MARKER_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[ \]\s*|TODO[:\s]+|ACTION(?:\s+ITEM)?[:\s]+|AI[:\s]+)(.+)$", re.IGNORECASE)
_OWNER_RE = re.compile(r"(?:^|\s)[@]((?:[A-Za-z][A-Za-z0-9._-]{0,29}))")
_DUE_RE = re.compile(r"\b(?:by|due)\s+(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class MeetingError(ValueError):
    """A meeting record is not valid."""


def _date(value: Any, name: str, allow_empty: bool = True) -> str:
    text = str(value or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise MeetingError(f"{name} must be a date (YYYY-MM-DD).")
    if not _DATE_RE.match(text):
        raise MeetingError(f"{name} must be a date (YYYY-MM-DD).")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise MeetingError(f"{name} is not a real date.") from exc
    return text


def extract_actions(notes: str) -> list[dict[str, Any]]:
    """Find action items on explicit marker lines only. Owner and due date are parsed when present."""
    items: list[dict[str, Any]] = []
    for line in str(notes or "").splitlines():
        match = _MARKER_RE.match(line)
        if not match:
            continue
        text = match.group(1).strip()
        if not text:
            continue
        owner_match = _OWNER_RE.search(text)
        owner = owner_match.group(1) if owner_match else ""
        if owner_match:
            text = (text[:owner_match.start()] + " " + text[owner_match.end():]).strip()
        due_match = _DUE_RE.search(text)
        due = ""
        if due_match:
            try:
                due = _date(due_match.group(1), "due")
            except MeetingError:
                due = ""
            text = (text[:due_match.start()] + " " + text[due_match.end():]).strip()
        text = " ".join(text.split()).strip(" -")
        if text:
            items.append({"text": text[:500], "owner": owner[:30], "due": due})
    return items[:100]


class MeetingStore:
    VERSION = 1

    def __init__(self, home: Path | str, clock: Any = time.time):
        self.home = Path(home)
        self.path = self.home / "meetings.json"
        self.clock = clock

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MeetingError("meetings.json could not be read as JSON. Fix or move the file aside.") from exc
        meetings = raw.get("meetings") if isinstance(raw, dict) else None
        if not isinstance(meetings, list):
            raise MeetingError("meetings.json must hold a meetings list.")
        return [m for m in meetings if isinstance(m, dict)]

    def _save(self, meetings: list[dict[str, Any]]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="meetings-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, "meetings": meetings[-200:]}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _summary(item: dict[str, Any]) -> dict[str, Any]:
        actions = item.get("action_items") or []
        return {
            "id": item["id"], "title": item.get("title", ""), "date": item.get("date", ""),
            "attendees": item.get("attendees") or [], "actions_total": len(actions),
            "actions_open": sum(1 for a in actions if a.get("status") != "done"),
            "created_at": item.get("created_at", 0), "updated_at": item.get("updated_at", 0),
        }

    def save(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise MeetingError("A meeting must be an object.")
        title = " ".join(str(payload.get("title") or "").split())
        if not title or len(title) > 200:
            raise MeetingError("title must be text of 1 to 200 characters.")
        date = _date(payload.get("date"), "date") or datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")
        notes = str(payload.get("notes") or "")
        if len(notes) > 200_000:
            raise MeetingError("notes are longer than 200000 characters.")
        raw_attendees = payload.get("attendees") if isinstance(payload.get("attendees"), list) else []
        attendees: list[str] = []
        for person in raw_attendees[:50]:
            name = " ".join(str(person or "").split())
            if name and len(name) <= 80 and name not in attendees:
                attendees.append(name)
        extract = payload.get("extract", True)
        if not isinstance(extract, bool):
            raise MeetingError("extract must be true or false.")
        now = self.clock()
        meetings = self._load()
        target = str(payload.get("id") or "").strip()
        existing = next((m for m in meetings if m.get("id") == target), None) if target else None
        if existing is None:
            item = {"id": uuid.uuid4().hex[:12], "created_at": now, "action_items": []}
            meetings.append(item)
        else:
            item = existing
        item.update({"title": title, "date": date, "attendees": attendees, "notes": notes, "updated_at": now})
        kept = list(item.get("action_items") or [])
        existing_texts = {a.get("text") for a in kept}
        added = 0
        if extract:
            for action in extract_actions(notes):
                if action["text"] in existing_texts:
                    continue
                kept.append({"id": uuid.uuid4().hex[:8], "text": action["text"], "owner": action["owner"],
                             "due": action["due"], "status": "open", "done_at": 0, "created_at": now})
                existing_texts.add(action["text"])
                added += 1
        item["action_items"] = kept[-200:]
        self._save(meetings)
        return {"ok": True, "meeting": item, "actions_added": added}

    def list(self, limit: Any = 50) -> dict[str, Any]:
        try:
            cap = int(limit)
        except (TypeError, ValueError) as exc:
            raise MeetingError("limit must be a whole number from 1 to 200.") from exc
        if not 1 <= cap <= 200:
            raise MeetingError("limit must be a whole number from 1 to 200.")
        rows = sorted(self._load(), key=lambda m: (str(m.get("date") or ""), float(m.get("updated_at") or 0)), reverse=True)
        return {"ok": True, "meetings": [self._summary(m) for m in rows[:cap]], "count": len(rows[:cap])}

    def get(self, meeting_id: Any) -> dict[str, Any]:
        target = str(meeting_id or "").strip()
        item = next((m for m in self._load() if m.get("id") == target), None)
        if item is None:
            raise MeetingError(f"No meeting with id '{target}' was found.")
        return {"ok": True, "meeting": item}

    def delete(self, meeting_id: Any) -> dict[str, Any]:
        target = str(meeting_id or "").strip()
        meetings = self._load()
        found = next((m for m in meetings if m.get("id") == target), None)
        if found is None:
            raise MeetingError(f"No meeting with id '{target}' was found.")
        self._save([m for m in meetings if m.get("id") != target])
        return {"ok": True, "deleted": self._summary(found)}

    def actions(self, status: Any = "open") -> dict[str, Any]:
        wanted = str(status or "open").strip().lower()
        if wanted not in ("open", "done", "all"):
            raise MeetingError("status must be open, done or all.")
        today = datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")
        out: list[dict[str, Any]] = []
        for meeting in self._load():
            for action in meeting.get("action_items") or []:
                if wanted != "all" and str(action.get("status") or "open") != wanted:
                    continue
                out.append({
                    "meeting_id": meeting["id"], "meeting": meeting.get("title", ""), "meeting_date": meeting.get("date", ""),
                    "id": action.get("id"), "text": action.get("text"), "owner": action.get("owner", ""),
                    "due": action.get("due", ""), "status": action.get("status", "open"),
                    "overdue": bool(action.get("due") and str(action.get("due")) < today and action.get("status") != "done"),
                })
        out.sort(key=lambda a: (str(a.get("due") or "9999-99-99"), str(a.get("meeting_date") or "")))
        return {"ok": True, "status": wanted, "actions": out, "count": len(out),
                "overdue": sum(1 for a in out if a["overdue"])}

    def action_done(self, meeting_id: Any, action_id: Any, done: Any = True) -> dict[str, Any]:
        if not isinstance(done, bool):
            raise MeetingError("done must be true or false.")
        mid, aid = str(meeting_id or "").strip(), str(action_id or "").strip()
        meetings = self._load()
        meeting = next((m for m in meetings if m.get("id") == mid), None)
        if meeting is None:
            raise MeetingError(f"No meeting with id '{mid}' was found.")
        action = next((a for a in meeting.get("action_items") or [] if a.get("id") == aid), None)
        if action is None:
            raise MeetingError(f"No action item with id '{aid}' was found in that meeting.")
        action["status"] = "done" if done else "open"
        action["done_at"] = self.clock() if done else 0
        meeting["updated_at"] = self.clock()
        self._save(meetings)
        saved = next(m for m in self._load() if m.get("id") == mid)
        saved_action = next(a for a in saved["action_items"] if a.get("id") == aid)
        return {"ok": True, "meeting_id": mid, "action": saved_action, "verified": saved_action.get("status") == ("done" if done else "open")}
