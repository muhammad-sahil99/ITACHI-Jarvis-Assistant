"""K7: business records — leads, follow-ups, quotes, invoices and orders.

A local JSON store (`business.json`). Totals are always computed from the line
items. Status changes are checked against a fixed list. No payment is taken and
no document is sent; an invoice marked paid is a record you changed."""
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

KINDS = ("leads", "quotes", "invoices", "orders")
LEAD_STAGES = ("new", "contacted", "qualified", "won", "lost")
QUOTE_STATUSES = ("draft", "sent", "accepted", "declined")
INVOICE_STATUSES = ("draft", "sent", "paid", "overdue")
ORDER_STATUSES = ("placed", "paid", "shipped", "delivered", "cancelled")
_PREFIX = {"quotes": "Q", "invoices": "INV", "orders": "ORD"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class BusinessError(ValueError):
    """A business record is not valid."""


def _date(value: Any, name: str, allow_empty: bool = True) -> str:
    text = str(value or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise BusinessError(f"{name} must be a date (YYYY-MM-DD).")
    if not _DATE_RE.match(text):
        raise BusinessError(f"{name} must be a date (YYYY-MM-DD).")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise BusinessError(f"{name} is not a real date.") from exc
    return text


def _text(value: Any, name: str, limit: int, required: bool = False) -> str:
    text = " ".join(str(value or "").split())
    if required and not text:
        raise BusinessError(f"{name} is required.")
    if len(text) > limit:
        raise BusinessError(f"{name} is longer than {limit} characters.")
    return text


def _money(value: Any, name: str) -> float:
    if isinstance(value, bool) or value is None or value == "":
        raise BusinessError(f"{name} must be a number of 0 or more.")
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise BusinessError(f"{name} must be a number of 0 or more.") from exc
    if amount < 0 or amount != amount or amount > 1_000_000_000:
        raise BusinessError(f"{name} must be a number from 0 to 1000000000.")
    return round(amount, 2)


def _items(raw: Any) -> tuple[list[dict[str, Any]], float]:
    if not isinstance(raw, list) or not raw or len(raw) > 100:
        raise BusinessError("items must be a list of 1 to 100 line items.")
    items: list[dict[str, Any]] = []
    total = 0.0
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise BusinessError("Each line item must be an object.")
        description = _text(item.get("description"), f"items[{index}].description", 300, required=True)
        qty_raw = item.get("qty", 1)
        if isinstance(qty_raw, bool):
            raise BusinessError(f"items[{index}].qty must be a number greater than 0.")
        try:
            qty = float(qty_raw)
        except (TypeError, ValueError) as exc:
            raise BusinessError(f"items[{index}].qty must be a number greater than 0.") from exc
        if qty <= 0 or qty > 1_000_000:
            raise BusinessError(f"items[{index}].qty must be a number from 0 to 1000000.")
        price = _money(item.get("unit_price_usd"), f"items[{index}].unit_price_usd")
        line = round(qty * price, 2)
        total += line
        items.append({"description": description, "qty": qty, "unit_price_usd": price, "line_total_usd": line})
    return items, round(total, 2)


class BusinessStore:
    VERSION = 1

    def __init__(self, home: Path | str, clock: Any = time.time):
        self.home = Path(home)
        self.path = self.home / "business.json"
        self.clock = clock

    def _load(self) -> dict[str, list[dict[str, Any]]]:
        empty = {kind: [] for kind in KINDS}
        if not self.path.exists():
            return empty
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BusinessError("business.json could not be read as JSON. Fix or move the file aside.") from exc
        if not isinstance(raw, dict):
            raise BusinessError("business.json must be an object.")
        for kind in KINDS:
            value = raw.get(kind, [])
            if not isinstance(value, list):
                raise BusinessError(f"business.json '{kind}' must be a list.")
            empty[kind] = [r for r in value if isinstance(r, dict)]
        return empty

    def _save(self, data: dict[str, list[dict[str, Any]]]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="business-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, **data}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    @staticmethod
    def _kind(kind: Any) -> str:
        name = str(kind or "").strip().lower()
        if name not in KINDS:
            raise BusinessError("kind must be one of: " + ", ".join(KINDS))
        return name

    def _number(self, data: dict[str, list[dict[str, Any]]], kind: str, now: float) -> str:
        year = datetime.fromtimestamp(now).strftime("%Y")
        taken = {str(r.get("number") or "") for r in data[kind]}
        seq = len(data[kind]) + 1
        while True:
            candidate = f"{_PREFIX[kind]}-{year}-{seq:04d}"
            if candidate not in taken:
                return candidate
            seq += 1

    def save(self, kind: Any, payload: Any) -> dict[str, Any]:
        name = self._kind(kind)
        if not isinstance(payload, dict):
            raise BusinessError("A record must be an object.")
        now = self.clock()
        with_lock = {"id": str(payload.get("id") or "").strip()}
        data = self._load()
        existing = next((r for r in data[name] if r.get("id") == with_lock["id"]), None) if with_lock["id"] else None
        if name == "leads":
            stage = str(payload.get("stage") or "new").strip().lower()
            if stage not in LEAD_STAGES:
                raise BusinessError("stage must be one of: " + ", ".join(LEAD_STAGES))
            value_raw = payload.get("value_usd")
            record = {
                "name": _text(payload.get("name"), "name", 200, required=True),
                "contact": _text(payload.get("contact"), "contact", 320),
                "source": _text(payload.get("source"), "source", 120),
                "stage": stage,
                "value_usd": _money(value_raw, "value_usd") if value_raw not in (None, "") else 0.0,
                "next_follow_up": _date(payload.get("next_follow_up"), "next_follow_up"),
                "notes": _text(payload.get("notes"), "notes", 4000),
            }
        else:
            customer = _text(payload.get("customer"), "customer", 200, required=True)
            items, total = _items(payload.get("items"))
            record = {"customer": customer, "items": items, "total_usd": total}
            if name == "quotes":
                status = str(payload.get("status") or "draft").strip().lower()
                if status not in QUOTE_STATUSES:
                    raise BusinessError("status must be one of: " + ", ".join(QUOTE_STATUSES))
                record.update({"status": status, "valid_until": _date(payload.get("valid_until"), "valid_until"),
                               "lead_id": _text(payload.get("lead_id"), "lead_id", 40), "notes": _text(payload.get("notes"), "notes", 4000)})
            elif name == "invoices":
                status = str(payload.get("status") or "draft").strip().lower()
                if status not in INVOICE_STATUSES:
                    raise BusinessError("status must be one of: " + ", ".join(INVOICE_STATUSES))
                record.update({"status": status, "due_date": _date(payload.get("due_date"), "due_date"),
                               "quote_id": _text(payload.get("quote_id"), "quote_id", 40), "notes": _text(payload.get("notes"), "notes", 4000),
                               "paid_at": now if status == "paid" else 0})
                if existing is not None and status == "paid" and existing.get("status") != "paid":
                    record["paid_at"] = now
            else:
                status = str(payload.get("status") or "placed").strip().lower()
                if status not in ORDER_STATUSES:
                    raise BusinessError("status must be one of: " + ", ".join(ORDER_STATUSES))
                history = list(existing.get("history") or []) if existing is not None else []
                if not history or history[-1].get("status") != status:
                    history.append({"status": status, "at": now, "note": _text(payload.get("note"), "note", 300)})
                record.update({"status": status, "tracking": _text(payload.get("tracking"), "tracking", 120),
                               "invoice_id": _text(payload.get("invoice_id"), "invoice_id", 40), "history": history[-50:]})
        if existing is None:
            record.update({"id": uuid.uuid4().hex[:12], "created_at": now, "updated_at": now})
            if name != "leads":
                record["number"] = self._number(data, name, now)
            data[name].append(record)
        else:
            record.update({"id": existing["id"], "created_at": existing.get("created_at", now), "updated_at": now})
            if name != "leads":
                record["number"] = existing.get("number") or self._number(data, name, now)
            data[name] = [record if r.get("id") == existing["id"] else r for r in data[name]]
        self._save(data)
        return {"ok": True, "kind": name, "record": record}

    def list(self, kind: Any, status: Any = "", limit: Any = 100) -> dict[str, Any]:
        name = self._kind(kind)
        wanted = str(status or "").strip().lower()
        try:
            cap = int(limit)
        except (TypeError, ValueError) as exc:
            raise BusinessError("limit must be a whole number from 1 to 500.") from exc
        if not 1 <= cap <= 500:
            raise BusinessError("limit must be a whole number from 1 to 500.")
        rows = [r for r in self._load()[name] if not wanted or str(r.get("status") or r.get("stage") or "").lower() == wanted]
        rows.sort(key=lambda r: float(r.get("updated_at") or 0), reverse=True)
        return {"ok": True, "kind": name, "records": rows[:cap], "count": len(rows[:cap])}

    def delete(self, kind: Any, record_id: Any) -> dict[str, Any]:
        name = self._kind(kind)
        target = str(record_id or "").strip()
        data = self._load()
        found = next((r for r in data[name] if r.get("id") == target), None)
        if found is None:
            raise BusinessError(f"No {name[:-1]} with id '{target}' was found.")
        data[name] = [r for r in data[name] if r.get("id") != target]
        self._save(data)
        return {"ok": True, "kind": name, "deleted": found}

    def follow_ups(self, on: Any = None) -> dict[str, Any]:
        day = _date(on, "on", allow_empty=False) if on else datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")
        due = [r for r in self._load()["leads"]
               if r.get("stage") not in ("won", "lost") and r.get("next_follow_up") and str(r["next_follow_up"]) <= day]
        due.sort(key=lambda r: str(r.get("next_follow_up") or ""))
        return {"ok": True, "on": day, "follow_ups": due, "count": len(due)}

    def summary(self) -> dict[str, Any]:
        data = self._load()
        day = datetime.fromtimestamp(self.clock()).strftime("%Y-%m-%d")
        open_leads = [r for r in data["leads"] if r.get("stage") not in ("won", "lost")]
        due = sorted([r for r in open_leads if r.get("next_follow_up") and str(r["next_follow_up"]) <= day],
                     key=lambda r: str(r.get("next_follow_up") or ""))
        unpaid = [r for r in data["invoices"] if r.get("status") in ("sent", "overdue")]
        open_orders = [r for r in data["orders"] if r.get("status") not in ("delivered", "cancelled")]
        return {
            "ok": True, "open_leads": len(open_leads), "follow_ups_due": len(due),
            "follow_ups": [{"id": r["id"], "name": r.get("name"), "next_follow_up": r.get("next_follow_up")} for r in due[:10]],
            "unpaid_invoices": len(unpaid), "unpaid_total_usd": round(sum(float(r.get("total_usd") or 0) for r in unpaid), 2),
            "open_orders": len(open_orders), "quotes": len(data["quotes"]),
        }
