"""K6: unified inbox and draft-reply approval.

Reads the inbox of connected email connectors (Gmail, Outlook) through their
real API actions. A reply is saved as a draft first. A draft is sent only after
explicit user confirmation (`confirm: true`, from the approval card), and it is
marked sent only when the connector read-back verifies it; no read-back means
`unknown`, never success."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

SOURCES: dict[str, dict[str, str]] = {
    "gmail": {"list": "list_messages", "read": "read_message", "send": "send_message", "label": "Gmail"},
    "outlook": {"list": "list_messages", "read": "read_message", "send": "send_message", "label": "Outlook"},
}
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InboxError(ValueError):
    """The inbox input is not valid."""


class InboxService:
    VERSION = 1

    def __init__(self, connectors: Any, home: Path | str, clock: Any = time.time):
        self.connectors = connectors
        self.home = Path(home)
        self.path = self.home / "inbox_drafts.json"
        self.clock = clock

    # ---------- storage ----------
    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InboxError("inbox_drafts.json could not be read as JSON.") from exc
        drafts = raw.get("drafts") if isinstance(raw, dict) else None
        if not isinstance(drafts, list):
            raise InboxError("inbox_drafts.json must hold a drafts list.")
        return [d for d in drafts if isinstance(d, dict)]

    def _save(self, drafts: list[dict[str, Any]]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="inbox-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, "drafts": drafts[-200:]}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ---------- inbox ----------
    def list(self, connector: Any = None, limit: Any = 20) -> dict[str, Any]:
        try:
            max_items = int(limit)
        except (TypeError, ValueError) as exc:
            raise InboxError("limit must be a whole number from 1 to 50.") from exc
        if not 1 <= max_items <= 50:
            raise InboxError("limit must be a whole number from 1 to 50.")
        wanted = str(connector or "").strip().lower()
        if wanted and wanted not in SOURCES:
            raise InboxError("connector must be gmail or outlook.")
        items: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for cid, spec in SOURCES.items():
            if wanted and cid != wanted:
                continue
            try:
                status = self.connectors.status(cid)
            except Exception as exc:
                skipped.append({"connector": cid, "state": "error", "reason": str(getattr(exc, "message", "") or exc)[:200]})
                continue
            state = str((status or {}).get("state") or "unknown")
            if state != "ready":
                skipped.append({"connector": cid, "state": state, "reason": str((status or {}).get("detail") or (status or {}).get("last_error") or "not connected")[:200]})
                continue
            args: dict[str, Any] = {"max_results": max_items}
            if cid == "outlook":
                args["folder"] = "inbox"
            try:
                result = self.connectors.act(cid, spec["list"], args)
            except Exception as exc:
                skipped.append({"connector": cid, "state": "error", "reason": str(getattr(exc, "message", "") or exc)[:200]})
                continue
            messages = result.get("messages") if isinstance(result, dict) else None
            if not isinstance(messages, list):
                skipped.append({"connector": cid, "state": state, "reason": "The connector returned no message list."})
                continue
            for msg in messages[:max_items]:
                if not isinstance(msg, dict):
                    continue
                mid = str(msg.get("id") or "")
                item = {
                    "connector": cid, "id": mid, "thread_id": str(msg.get("thread_id") or ""),
                    "subject": str(msg.get("subject") or "(no subject)")[:300],
                    "from": str(msg.get("from") or "")[:320], "received": str(msg.get("received") or ""),
                    "preview": str(msg.get("preview") or msg.get("snippet") or "")[:500],
                }
                # Gmail list returns ids only; read the message for its headers and snippet.
                if mid and not item["from"] and not item["received"] and "read" in spec:
                    try:
                        full = self.connectors.act(cid, spec["read"], {"id": mid})
                        if isinstance(full, dict):
                            item["subject"] = str(full.get("subject") or item["subject"])[:300]
                            item["from"] = str(full.get("from") or "")[:320]
                            item["received"] = str(full.get("date") or full.get("received") or "")[:80]
                            item["preview"] = str(full.get("snippet") or full.get("body") or "")[:500]
                    except Exception as exc:
                        item["read_error"] = str(getattr(exc, "message", "") or exc)[:200]
                items.append(item)
        items.sort(key=lambda i: i["received"], reverse=True)
        return {"ok": True, "items": items[:max_items], "count": len(items[:max_items]), "skipped": skipped}

    # ---------- drafts ----------
    def draft(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise InboxError("A draft must be an object.")
        cid = str(payload.get("connector") or "").strip().lower()
        if cid not in SOURCES:
            raise InboxError("connector must be gmail or outlook.")
        to = str(payload.get("to") or "").strip()
        subject = str(payload.get("subject") or "").strip()
        body = str(payload.get("body") or "").strip()
        if not _EMAIL_RE.match(to) or len(to) > 320:
            raise InboxError("to must be one email address.")
        if not subject or len(subject) > 300:
            raise InboxError("subject must be text of 1 to 300 characters.")
        if not body or len(body) > 20000:
            raise InboxError("body must be text of 1 to 20000 characters.")
        now = self.clock()
        item = {
            "id": uuid.uuid4().hex[:12], "connector": cid, "to": to, "subject": subject, "body": body,
            "reply_to": str(payload.get("reply_to") or "")[:200], "status": "draft", "created_at": now,
            "sent_at": 0, "detail": "", "verify_state": "",
        }
        drafts = self._load()
        drafts.append(item)
        self._save(drafts)
        return {"ok": True, "draft": item, "requires_approval": True}

    def drafts(self) -> dict[str, Any]:
        items = sorted(self._load(), key=lambda d: float(d.get("created_at") or 0), reverse=True)
        return {"ok": True, "drafts": items, "count": len(items)}

    def send_draft(self, draft_id: Any, confirm: Any) -> dict[str, Any]:
        if confirm is not True:
            raise InboxError("Sending a draft needs explicit user confirmation (confirm: true) after the approval card.")
        target = str(draft_id or "").strip()
        if not target:
            raise InboxError("draft_id is required.")
        drafts = self._load()
        item = next((d for d in drafts if d.get("id") == target), None)
        if item is None:
            raise InboxError(f"No draft with id '{target}' was found.")
        if item.get("status") == "sent":
            raise InboxError("This draft was already sent.")
        cid = str(item.get("connector") or "")
        spec = SOURCES.get(cid)
        if spec is None:
            raise InboxError("The draft connector is not supported.")
        args = {"to": item["to"], "subject": item["subject"], "body": item["body"]}
        try:
            result = self.connectors.act(cid, spec["send"], args)
        except Exception as exc:
            item["status"] = "failed"
            item["detail"] = str(getattr(exc, "message", "") or exc)[:300]
            self._save(drafts)
            return {"ok": False, "draft": item, "verify_state": "failed", "detail": item["detail"]}
        try:
            verification = self.connectors.verify(cid, spec["send"], args, result if isinstance(result, dict) else {})
        except Exception as exc:
            verification = {"verified": False, "state": "unknown", "detail": str(getattr(exc, "message", "") or exc)[:300]}
        state = "unknown" if verification.get("unverifiable") else str(verification.get("state") or ("verified" if verification.get("verified") else "failed"))
        if state == "failed" and not verification.get("unverifiable") and verification.get("verified") is False and not verification.get("detail"):
            state = "failed"
        item["verify_state"] = state
        item["detail"] = str(verification.get("detail") or "")[:300]
        item["status"] = {"verified": "sent", "unknown": "unverified", "failed": "failed"}.get(state, "failed")
        item["sent_at"] = self.clock()
        self._save(drafts)
        return {"ok": state == "verified", "draft": item, "verify_state": state, "detail": item["detail"]}
