"""Group K host checks: K3-K12 Python features. K1 palette is in C#."""
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zlib
from http.client import HTTPConnection
from pathlib import Path

from jarvis_ai.briefing import BriefingService
from jarvis_ai.business import BusinessError, BusinessStore
from jarvis_ai.documents import DocumentError, extract_fields, fill_form, pdf_text
from jarvis_ai.features import DEFAULT_FEATURES, FeatureStore
from jarvis_ai.health import scan as health_scan
from jarvis_ai.inbox import InboxError, InboxService
from jarvis_ai.meetings import MeetingStore, extract_actions
from jarvis_ai.plan import PlanError, dry_run
from jarvis_ai.scheduler import SchedulerError, SchedulerService
from jarvis_ai.sidecar import Dispatcher
from jarvis_ai.usage_report import TaskMetricStore, report as usage_report


def _build_pdf(objects, root=1):
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for num, body in objects:
        offsets[num] = len(out)
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        out += f"{num} 0 obj\n".encode() + raw + b"\nendobj\n"
    xref = len(out)
    size = max(offsets) + 1
    out += f"xref\n0 {size}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, size):
        if num in offsets:
            out += f"{offsets[num]:010d} 00000 n \n".encode()
        else:
            out += b"0000000000 00000 f \n"
    out += f"trailer\n<< /Size {size} /Root {root} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _text_pdf(content, flate=True):
    if flate:
        stream = b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(zlib.compress(content)) + zlib.compress(content) + b"\nendstream"
    else:
        stream = b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"
    return _build_pdf([
        (1, "<< /Type /Catalog /Pages 2 0 R >>"),
        (2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
        (3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R >>"),
        (4, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"),
        (5, stream),
    ])


def _form_pdf():
    return _build_pdf([
        (1, "<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [5 0 R 6 0 R] >> >>"),
        (2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
        (3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [5 0 R 6 0 R] >>"),
        (5, "<< /Type /Annot /Subtype /Widget /FT /Tx /T (name) /V () /Rect [72 700 300 724] >>"),
        (6, "<< /Type /Annot /Subtype /Widget /FT /Tx /T (date) /Rect [72 670 300 694] >>"),
    ])


class PlanK3Tests(unittest.TestCase):
    KNOWN = {"browser.open_tab", "browser.click", "connector.slack.send_message", "memory.remember"}

    def test_dry_run_reports_sites_risks_and_estimate_without_executing(self):
        result = dry_run(
            "Email the lead list to Sam",
            [
                {"method": "browser.open_tab", "args": {"url": "https://example.com/inbox"}},
                {"method": "browser.click", "args": {"tab_id": "t1", "name": "Send"}, "risk": "send"},
                {"method": "connector.slack.send_message", "target": "Sam", "args": {"channel": "C1"}},
                {"method": "memory.remember", "args": {"namespace": "shared", "key": "k", "content": "c"}},
            ],
            self.KNOWN, [{"to": "Atlas", "goal": "check list"}],
        )
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["executed"])
        self.assertFalse(result["blocked"])
        self.assertEqual(result["sites"], ["browser (open tab)", "example.com", "local", "slack"])
        self.assertEqual(result["risks"]["send"], 2)  # explicit send + inferred from send_message
        self.assertEqual(result["steps"][3]["risk"], "write")
        self.assertEqual(result["steps_needing_approval"], 2)
        self.assertEqual(result["estimated_actions"], 4)
        self.assertEqual(result["estimated_model_calls"], 3)  # planning + 1 delegation + summary
        self.assertTrue(result["steps"][0]["approval_required"] is False)
        self.assertEqual(result["delegations"][0]["to"], "Atlas")

    def test_unknown_tool_and_missing_args_are_flagged(self):
        result = dry_run("Bad plan", [
            {"method": "browser.snapshot", "args": {}},
            {"method": "browser.navigate", "args": {"tab_id": "t1"}},
            {"method": "browser.click", "args": {"name": "Go"}},
            {"method": "memory.remember", "args": {}, "risk": "nonsense"},
        ], self.KNOWN)
        self.assertTrue(result["blocked"])
        self.assertTrue(all(not step["ok"] for step in result["steps"]))
        problems = " ".join(" ".join(s["problems"]) for s in result["steps"])
        self.assertIn("Unknown tool: browser.snapshot", problems)
        self.assertIn("Missing url", problems)
        self.assertIn("Missing tab_id", problems)
        self.assertIn("Risk must be one of", problems)

    def test_bad_input_and_switch_gate(self):
        with self.assertRaises(PlanError):
            dry_run("", [], self.KNOWN)
        with self.assertRaises(PlanError):
            dry_run("goal", "not a list", self.KNOWN)
        with self.assertRaises(PlanError):
            dry_run("goal", [{}] * 51, self.KNOWN)
        with tempfile.TemporaryDirectory() as tmp:
            disp = Dispatcher(Path(tmp))
            out = disp.dispatch("plan.dry_run", {"goal": "Open the site", "actions": [{"method": "browser.open_tab", "args": {"url": "https://example.com"}}]})
            self.assertTrue(out["dry_run"])
            self.assertIn("browser.open_tab", disp._known_tool_names())
            FeatureStore(tmp).set("K3", False)
            with self.assertRaises(Exception) as ctx:
                Dispatcher(Path(tmp)).dispatch("plan.dry_run", {"goal": "x", "actions": []})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class SchedulerK4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.now = 1_800_000_000.0  # fixed clock
        self.fired = []
        self.sched = SchedulerService(self.home, emit=lambda n, d: self.fired.append((n, d)), clock=lambda: self.now)

    def tearDown(self):
        self.sched.stop()
        self.tmp.cleanup()

    def test_daily_job_fires_once_when_due_and_moves_to_the_next_day(self):
        job = self.sched.save_job({"name": "Morning check", "prompt": "Give me the daily briefing", "kind": "daily", "time": "09:00"})["job"]
        self.assertGreater(job["next_run"], self.now)
        self.assertEqual(self.sched.tick(), [])
        self.now = job["next_run"] + 1
        fired = self.sched.tick()
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["name"], "Morning check")
        self.assertEqual(self.fired[0][0], "scheduler.due")
        self.assertEqual(self.fired[0][1]["prompt"], "Give me the daily briefing")
        stored = self.sched.list()["jobs"][0]
        self.assertEqual(stored["last_run"], self.now)
        self.assertAlmostEqual(stored["next_run"], job["next_run"] + 86400, delta=1)
        self.assertEqual(self.sched.tick(), [])
        saved = json.loads((self.home / "schedules.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["jobs"][0]["name"], "Morning check")

    def test_interval_job_disabled_job_and_trigger_cooldown(self):
        interval = self.sched.save_job({"name": "Ping", "prompt": "check", "kind": "interval", "every_minutes": 15})["job"]
        disabled = self.sched.save_job({"name": "Off", "prompt": "never", "kind": "daily", "time": "10:00", "enabled": False})["job"]
        self.assertEqual(disabled["next_run"], 0)
        self.now = interval["next_run"]
        self.assertEqual([j["name"] for j in self.sched.tick()], ["Ping"])
        trigger = self.sched.save_trigger({"name": "Hot CPU", "event": "hardware.alert", "prompt": "Explain the alert", "cooldown_s": 60})["trigger"]
        self.assertTrue(trigger["enabled"])
        first = self.sched.observe_event("hardware.alert", {"message": "hot"})
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["kind"], "trigger")
        self.assertEqual(first[0]["event"], "hardware.alert")
        self.assertEqual(self.sched.observe_event("hardware.alert", {"message": "hot again"}), [])
        self.now += 61
        again = self.sched.observe_event("hardware.alert", {"message": "hot again"})
        self.assertEqual(len(again), 1)
        self.assertEqual(self.sched.observe_event("ui.open", {}), [])

    def test_validation_and_route_gate(self):
        with self.assertRaises(SchedulerError):
            self.sched.save_job({"name": "x", "prompt": "p", "kind": "daily", "time": "25:00"})
        with self.assertRaises(SchedulerError):
            self.sched.save_job({"name": "x", "prompt": "p", "kind": "interval", "every_minutes": 0})
        with self.assertRaises(SchedulerError):
            self.sched.save_trigger({"name": "x", "event": "not.an.event", "prompt": "p"})
        with self.assertRaises(SchedulerError):
            self.sched.delete_job("nope")
        disp = Dispatcher(self.home)
        saved = disp.dispatch("scheduler.save_job", {"name": "Evening wrap", "prompt": "End-of-day report", "kind": "daily", "time": "17:30"})
        self.assertEqual(saved["job"]["name"], "Evening wrap")
        self.assertEqual(disp.dispatch("scheduler.list", {})["count"] if "count" in disp.dispatch("scheduler.list", {}) else len(disp.dispatch("scheduler.list", {})["jobs"]), 1)
        self.assertFalse(disp.dispatch("scheduler.status", {})["running"])
        self.assertTrue(disp.dispatch("scheduler.start", {"interval_s": 60})["running"])
        self.assertFalse(disp.dispatch("scheduler.stop", {})["running"])
        deleted = disp.dispatch("scheduler.delete_job", {"id": saved["job"]["id"]})
        self.assertEqual(deleted["deleted"]["name"], "Evening wrap")
        self.assertTrue((self.home / "schedules.json").exists())
        FeatureStore(self.home).set("K4", False)
        with self.assertRaises(Exception) as ctx:
            Dispatcher(self.home).dispatch("scheduler.list", {})
        self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class BriefingK5Tests(unittest.TestCase):
    def test_briefing_uses_real_route_data_and_reports_missing_sources_honestly(self):
        features = {k: True for k in ("I1", "K4", "K7", "K9", "J6")}

        def fake(method, params):
            if method == "features.get":
                return {"features": features}
            if method == "hardware.status":
                return {"cpu": {"percent": 12.5}, "memory": {"percent": 48.0}, "disks": [{"mount": "C:", "percent": 61}],
                        "alerts": [{"active": True, "message": "CPU temperature high"}], "sensors": {"notes": ["no fan sensors"]}}
            if method == "providers.quota":
                return {"quota": [{"requests": 9, "failed_requests": 1, "input_tokens": 1000, "output_tokens": 500, "cost_usd": 0.0123}]}
            if method == "connectors.list":
                return [{"id": "gmail", "name": "Gmail", "state": "ready"}, {"id": "slack", "name": "Slack", "state": "needs_auth", "detail": "token expired"}]
            if method == "scheduler.list":
                return {"jobs": [{"name": "Morning check", "kind": "daily", "time": "09:00", "enabled": True, "next_run": 5}]}
            if method == "business.summary":
                return {"open_leads": 3, "follow_ups_due": 1, "follow_ups": [{"name": "Ada", "next_follow_up": "2026-12-29"}],
                        "unpaid_invoices": 2, "unpaid_total_usd": 150.5, "open_orders": 4}
            if method == "meetings.actions":
                return {"actions": [{"text": "Send quote", "owner": "Sam", "due": "2026-12-30"}]}
            if method == "benchmark.list":
                return {"runs": [{"completion_rate": 0.8333, "verified": 5, "total": 6, "ran_at": "2026-12-29"}], "goal_rate": 0.7}
            raise AssertionError("unexpected " + method)

        out = BriefingService(fake, clock=lambda: 1_800_000_000.0).get("morning")
        self.assertEqual(out["kind"], "morning")
        self.assertIn("Daily briefing", out["title"])
        text = out["text"]
        self.assertIn("CPU load: 12.5%", text)
        self.assertIn("Active hardware alerts: 1", text)
        self.assertIn("Requests: 9 ok, 1 failed (success rate 90%)", text)
        self.assertIn("Slack is needs_auth: token expired", text)
        self.assertIn("Morning check (09:00)", text)
        self.assertIn("Unpaid invoices: 2 ($150.50)", text)
        self.assertIn("Send quote @Sam by 2026-12-30", text)
        self.assertIn("83%", text)
        self.assertEqual([s["id"] for s in out["sections"]], ["hardware", "usage", "connectors", "schedule", "business", "meetings", "benchmark"])
        evening = BriefingService(fake, clock=lambda: 1_800_000_000.0).get("evening")
        self.assertIn("End-of-day report", evening["title"])
        self.assertNotIn("benchmark", [s["id"] for s in evening["sections"]])

    def test_off_feature_and_failing_source_are_reported_not_hidden(self):
        features = {k: False for k in ("I1", "K4", "K7", "K9", "J6")}

        def fake(method, params):
            if method == "features.get":
                return {"features": features}
            if method == "hardware.status":
                raise RuntimeError("sensor bus failed")
            if method == "providers.quota":
                raise RuntimeError("ledger unreadable")
            if method == "connectors.list":
                return []
            raise AssertionError("unexpected " + method)

        out = BriefingService(fake).get("morning")
        by_id = {s["id"]: " ".join(s["lines"]) for s in out["sections"]}
        self.assertIn("switched off", by_id["hardware"])
        self.assertIn("not available", by_id["usage"])
        self.assertIn("ledger unreadable", by_id["usage"])
        self.assertNotIn("schedule", by_id)
        self.assertIn("switched off", by_id["benchmark"])
        with self.assertRaises(Exception):
            BriefingService(fake).get("night")

    def test_route_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = Dispatcher(Path(tmp))
            out = disp.dispatch("briefing.get", {"kind": "morning"})
            self.assertTrue(out["ok"])
            self.assertTrue(any(s["id"] == "hardware" for s in out["sections"]))
            FeatureStore(tmp).set("K5", False)
            with self.assertRaises(Exception) as ctx:
                Dispatcher(Path(tmp)).dispatch("briefing.get", {"kind": "morning"})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class FakeInboxConnectors:
    def __init__(self, verify_state="verified"):
        self.verify_state = verify_state
        self.sent = []
        self.fail_send = False
        self.states = {"gmail": {"state": "ready", "detail": "ready"}, "outlook": {"state": "needs_auth", "detail": "token expired"}}

    def status(self, cid):
        return self.states[cid]

    def act(self, cid, action, args):
        if cid == "gmail" and action == "list_messages":
            return {"ok": True, "messages": [{"id": "m1", "thread_id": "t1"}, {"id": "m2", "thread_id": "t2"}]}
        if cid == "gmail" and action == "read_message":
            data = {"m1": {"subject": "Quote request", "from": "ada@example.com", "date": "2026-12-29", "snippet": "Please send a quote"},
                    "m2": {"subject": "Invoice paid", "from": "sam@example.com", "date": "2026-12-28", "snippet": "Paid today"}}
            return {"ok": True, **data[args["id"]]}
        if action == "send_message":
            if self.fail_send:
                raise RuntimeError("smtp rejected")
            self.sent.append((cid, args))
            return {"ok": True, "id": "sent-1", "accepted": True}
        raise AssertionError(f"unexpected {cid}.{action}")

    def verify(self, cid, action, args, evidence):
        if self.verify_state == "unverified":
            return {"verified": False, "unverifiable": True, "detail": "no read-back"}
        if self.verify_state == "failed":
            return {"verified": False, "state": "failed", "detail": "not in Sent"}
        return {"verified": True, "state": "verified", "detail": "found in Sent"}


class InboxK6Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.conn = FakeInboxConnectors()
        self.inbox = InboxService(self.conn, self.home, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_inbox_reads_messages_and_reports_unconnected_connectors(self):
        out = self.inbox.list()
        self.assertEqual([i["id"] for i in out["items"]], ["m1", "m2"])
        self.assertEqual(out["items"][0]["subject"], "Quote request")
        self.assertEqual(out["items"][0]["from"], "ada@example.com")
        self.assertEqual(out["items"][1]["received"], "2026-12-28")
        self.assertEqual(out["skipped"], [{"connector": "outlook", "state": "needs_auth", "reason": "token expired"}])
        with self.assertRaises(InboxError):
            self.inbox.list(connector="slack")
        with self.assertRaises(InboxError):
            self.inbox.list(limit=0)

    def test_draft_needs_approval_and_is_sent_only_when_verified(self):
        draft = self.inbox.draft({"connector": "gmail", "to": "ada@example.com", "subject": "Re: Quote request", "body": "Here is the quote."})
        self.assertTrue(draft["requires_approval"])
        self.assertEqual(draft["draft"]["status"], "draft")
        self.assertEqual(self.inbox.drafts()["count"], 1)
        with self.assertRaises(InboxError):
            self.inbox.send_draft(draft["draft"]["id"], False)
        self.assertEqual(self.conn.sent, [])
        sent = self.inbox.send_draft(draft["draft"]["id"], True)
        self.assertTrue(sent["ok"])
        self.assertEqual(sent["verify_state"], "verified")
        self.assertEqual(sent["draft"]["status"], "sent")
        self.assertEqual(self.conn.sent[0][1]["to"], "ada@example.com")
        with self.assertRaises(InboxError):
            self.inbox.send_draft(draft["draft"]["id"], True)
        # No pool of unconfirmed success: second draft with no read-back is unverified.
        self.conn.verify_state = "unverified"
        second = self.inbox.draft({"connector": "gmail", "to": "sam@example.com", "subject": "Hi", "body": "Hello"})
        result = self.inbox.send_draft(second["draft"]["id"], True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["verify_state"], "unknown")
        self.assertEqual(result["draft"]["status"], "unverified")
        self.assertFalse(self.inbox.send_draft(self.inbox.draft({"connector": "gmail", "to": "a@b.co", "subject": "x", "body": "y"})["draft"]["id"], True)["ok"])

    def test_bad_draft_input(self):
        with self.assertRaises(InboxError):
            self.inbox.draft({"connector": "gmail", "to": "not-an-email", "subject": "s", "body": "b"})
        with self.assertRaises(InboxError):
            self.inbox.draft({"connector": "slack", "to": "a@b.co", "subject": "s", "body": "b"})
        with self.assertRaises(InboxError):
            self.inbox.draft({"connector": "gmail", "to": "a@b.co", "subject": "", "body": "b"})
        with self.assertRaises(InboxError):
            self.inbox.send_draft("missing", True)

    def test_routes_and_feature_gate(self):
        disp = Dispatcher(self.home)
        listed = disp.dispatch("inbox.list", {})
        self.assertEqual(listed["items"], [])
        self.assertEqual({s["connector"] for s in listed["skipped"]}, {"gmail", "outlook"})
        draft = disp.dispatch("inbox.draft", {"connector": "gmail", "to": "ada@example.com", "subject": "Hi", "body": "Text"})
        self.assertEqual(disp.dispatch("inbox.drafts", {})["count"], 1)
        with self.assertRaises(Exception):
            disp.dispatch("inbox.send_draft", {"draft_id": draft["draft"]["id"]})
        FeatureStore(self.home).set("K6", False)
        with self.assertRaises(Exception) as ctx:
            Dispatcher(self.home).dispatch("inbox.list", {})
        self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class BusinessK7Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = BusinessStore(self.home, clock=lambda: 1_800_000_000.0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_leads_follow_ups_and_summary(self):
        lead = self.store.save("leads", {"name": "Ada Ltd", "contact": "ada@example.com", "stage": "qualified", "value_usd": "1200", "next_follow_up": "2026-12-29"})["record"]
        self.assertEqual(lead["stage"], "qualified")
        self.assertEqual(lead["value_usd"], 1200.0)
        self.store.save("leads", {"name": "Old Co", "stage": "won", "next_follow_up": "2026-12-01"})
        due = self.store.follow_ups(on="2026-12-29")
        self.assertEqual([l["name"] for l in due["follow_ups"]], ["Ada Ltd"])
        summary = self.store.summary()
        self.assertEqual(summary["open_leads"], 1)
        self.assertEqual(summary["follow_ups_due"], 1)

    def test_quotes_invoices_orders_compute_totals_and_keep_history(self):
        quote = self.store.save("quotes", {"customer": "Ada Ltd", "items": [{"description": "Design", "qty": 2, "unit_price_usd": 50}, {"description": "Hosting", "qty": 1, "unit_price_usd": 19.99}]})["record"]
        self.assertEqual(quote["total_usd"], 119.99)
        self.assertTrue(quote["number"].startswith("Q-"))
        invoice = self.store.save("invoices", {"customer": "Ada Ltd", "quote_id": quote["id"], "due_date": "2026-12-30", "status": "sent", "items": [{"description": "Design", "qty": 1, "unit_price_usd": 100}]})["record"]
        self.assertEqual(invoice["total_usd"], 100.0)
        self.assertEqual(invoice["paid_at"], 0)
        paid = self.store.save("invoices", {"id": invoice["id"], "customer": "Ada Ltd", "status": "paid", "due_date": "2026-12-30", "items": [{"description": "Design", "qty": 1, "unit_price_usd": 100}]})["record"]
        self.assertEqual(paid["status"], "paid")
        self.assertGreater(paid["paid_at"], 0)
        order = self.store.save("orders", {"customer": "Ada Ltd", "items": [{"description": "Box", "qty": 3, "unit_price_usd": 10}]})["record"]
        order2 = self.store.save("orders", {"id": order["id"], "customer": "Ada Ltd", "status": "shipped", "tracking": "TRK-1", "items": [{"description": "Box", "qty": 3, "unit_price_usd": 10}]})["record"]
        self.assertEqual(order2["number"], order["number"])
        self.assertEqual([h["status"] for h in order2["history"]], ["placed", "shipped"])
        summary = self.store.summary()
        self.assertEqual(summary["unpaid_invoices"], 0)  # invoice was marked paid
        self.assertEqual(summary["open_orders"], 1)
        self.assertEqual(self.store.list("orders", status="shipped")["count"], 1)
        self.assertEqual(self.store.delete("orders", order["id"])["deleted"]["id"], order["id"])

    def test_validation_and_damaged_file(self):
        with self.assertRaises(BusinessError):
            self.store.save("leads", {"name": ""})
        with self.assertRaises(BusinessError):
            self.store.save("leads", {"name": "A", "stage": "maybe"})
        with self.assertRaises(BusinessError):
            self.store.save("leads", {"name": "A", "next_follow_up": "2026-13-40"})
        with self.assertRaises(BusinessError):
            self.store.save("quotes", {"customer": "A", "items": []})
        with self.assertRaises(BusinessError):
            self.store.save("invoices", {"customer": "A", "items": [{"description": "x", "qty": 1, "unit_price_usd": -5}]})
        with self.assertRaises(BusinessError):
            self.store.save("orders", {"customer": "A", "items": [{"description": "x", "qty": 1, "unit_price_usd": 1}], "status": "lost"})
        (self.home / "business.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(BusinessError):
            self.store.list("leads")

    def test_routes_and_gate(self):
        disp = Dispatcher(self.home)
        saved = disp.dispatch("business.save", {"kind": "leads", "record": {"name": "Route Lead"}})
        self.assertEqual(saved["record"]["name"], "Route Lead")
        self.assertEqual(disp.dispatch("business.list", {"kind": "leads"})["count"], 1)
        self.assertEqual(disp.dispatch("business.summary", {})["open_leads"], 1)
        FeatureStore(self.home).set("K7", False)
        with self.assertRaises(Exception) as ctx:
            Dispatcher(self.home).dispatch("business.summary", {})
        self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class DocumentsK8Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pdf_text_layer_is_read_with_flate_and_tj(self):
        content = b"BT /F1 12 Tf 72 720 Td (Hello JARVIS) Tj 0 -14 Td [(Line ) -20 (two)] TJ ET"
        for flate in (True, False):
            raw = _text_pdf(content, flate=flate)
            info = pdf_text(raw)
            self.assertTrue(info["has_text_layer"])
            self.assertFalse(info["needs_ocr"])
            self.assertIn("Hello JARVIS", info["text"])
            self.assertIn("Line two", info["text"])
            self.assertIn("\n", info["text"])

    def test_scan_without_text_layer_is_reported_as_needing_ocr(self):
        image = b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /Filter /DCTDecode /Length 4 >>\nstream\n\xff\xd8\xff\xd9\nendstream"
        raw = _build_pdf([
            (1, "<< /Type /Catalog /Pages 2 0 R >>"),
            (2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            (3, "<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>"),
            (5, image),
        ])
        info = pdf_text(raw)
        self.assertFalse(info["has_text_layer"])
        self.assertTrue(info["needs_ocr"])
        self.assertIn("OCR is not built in", info["note"])

    def test_read_errors_are_clear(self):
        with self.assertRaises(DocumentError):
            pdf_text(b"not a pdf at all")
        with self.assertRaises(DocumentError):
            pdf_text(b"%PDF-1.4\n1 0 obj << /Encrypt 2 0 R >> endobj\n")
        disp = Dispatcher(self.dir)
        for params in ({"path": str(self.dir / "missing.pdf")}, {"path": str(self.dir / "x.pdf"), "max_chars": 5}):
            with self.assertRaises(Exception) as ctx:
                disp.dispatch("documents.read", params)
            self.assertEqual(getattr(ctx.exception, "code", ""), "bad_request")

    def test_field_extraction_builtin_and_custom(self):
        text = "Invoice INV-2026-0042 dated 2026-12-29 for $1,250.00 from ada@example.com or sam@example.com. Order ORD-77."
        builtin = extract_fields(text)
        self.assertEqual(builtin["fields"]["emails"], ["ada@example.com", "sam@example.com"])
        self.assertEqual(builtin["fields"]["dates"], ["2026-12-29"])
        self.assertEqual(builtin["fields"]["amounts"], ["$1,250.00"])
        self.assertEqual(builtin["fields"]["invoice_numbers"], ["INV-2026-0042"])
        custom = extract_fields(text, {"order": r"(ORD-\d+)", "missing": r"ZZZ-\d+"})
        self.assertEqual(custom["fields"], {"order": ["ORD-77"], "missing": []})
        with self.assertRaises(DocumentError):
            extract_fields(text, {"bad": r"("})
        with self.assertRaises(DocumentError):
            extract_fields(text, {})

    def test_fill_form_writes_values_and_reads_them_back(self):
        source = self.dir / "form.pdf"
        source.write_bytes(_form_pdf())
        out_path = self.dir / "filled.pdf"
        result = fill_form(source, {"name": "Ada Lovelace (QA)", "date": "2026-12-29"}, out_path)
        self.assertTrue(result["ok"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["read_back"], {"name": "Ada Lovelace (QA)", "date": "2026-12-29"})
        self.assertTrue(out_path.is_file())
        raw = out_path.read_bytes()
        self.assertIn(b"/V (Ada Lovelace \\(QA\\))", raw)
        self.assertIn(b"/NeedAppearances true", raw)
        startxref = int(raw.rsplit(b"startxref\n", 1)[1].split(b"\n", 1)[0])
        self.assertEqual(raw[startxref:startxref + 4], b"xref")
        # Source file is untouched when out_path is different.
        self.assertNotIn(b"Ada Lovelace", source.read_bytes())
        with self.assertRaises(DocumentError):
            fill_form(source, {"nope": "x"}, out_path)
        with self.assertRaises(DocumentError):
            fill_form(source, {}, out_path)
        noform = self.dir / "plain.pdf"
        noform.write_bytes(_text_pdf(b"BT (Hi) Tj ET"))
        with self.assertRaises(DocumentError):
            fill_form(noform, {"name": "x"}, self.dir / "out.pdf")

    def test_routes_and_gate(self):
        pdf = self.dir / "doc.pdf"
        pdf.write_bytes(_text_pdf(b"BT (Contact ada@example.com) Tj ET"))
        disp = Dispatcher(self.dir)
        read = disp.dispatch("documents.read", {"path": str(pdf)})
        self.assertIn("ada@example.com", read["text"])
        extracted = disp.dispatch("documents.extract", {"path": str(pdf)})
        self.assertEqual(extracted["fields"]["emails"], ["ada@example.com"])
        form = self.dir / "form.pdf"
        form.write_bytes(_form_pdf())
        filled = disp.dispatch("documents.fill_form", {"path": str(form), "values": {"name": "Sam"}, "out_path": str(self.dir / "out.pdf")})
        self.assertTrue(filled["verified"])
        FeatureStore(self.dir).set("K8", False)
        with self.assertRaises(Exception) as ctx:
            Dispatcher(self.dir).dispatch("documents.read", {"path": str(pdf)})
        self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class MeetingsK9Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = MeetingStore(self.home, clock=lambda: 1_800_000_000.0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_action_lines_are_extracted_with_owner_and_due_date(self):
        notes = "Meeting started.\n- [ ] Send the quote @Sam by 2026-12-30\nTODO: Call the supplier\nACTION: Review invoice @ada due 2026-12-28\nWe talked about pricing.\nAI: Update the CRM\nTODO: No owner here\n"
        items = extract_actions(notes)
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0], {"text": "Send the quote", "owner": "Sam", "due": "2026-12-30"})
        self.assertEqual(items[1], {"text": "Call the supplier", "owner": "", "due": ""})
        self.assertEqual(items[2], {"text": "Review invoice", "owner": "ada", "due": "2026-12-28"})
        self.assertEqual(items[3]["text"], "Update the CRM")
        self.assertEqual(extract_actions("Just prose with no markers."), [])

    def test_save_list_actions_done_and_delete(self):
        saved = self.store.save({"title": "Quote review", "date": "2026-12-29", "attendees": ["Ada", "Sam"],
                                 "notes": "TODO: Send the quote @Sam by 2026-12-30\n- [ ] Book follow-up @Ada by 2027-02-01"})
        self.assertEqual(saved["actions_added"], 2)
        meeting = saved["meeting"]
        # Re-saving the same notes does not duplicate action items.
        again = self.store.save({"id": meeting["id"], "title": "Quote review", "date": "2026-12-29", "notes": meeting["notes"]})
        self.assertEqual(again["actions_added"], 0)
        self.assertEqual(len(again["meeting"]["action_items"]), 2)
        self.assertEqual(self.store.list()["meetings"][0]["actions_open"], 2)
        actions = self.store.actions("open")
        self.assertEqual(actions["count"], 2)
        self.assertEqual(actions["overdue"], 1)  # 2026-12-30 is before the fixed clock day (2027-01-15)
        meeting = self.store.get(meeting["id"])["meeting"]
        action_id = next(a["id"] for a in meeting["action_items"] if "follow-up" in a["text"])
        done = self.store.action_done(meeting["id"], action_id, True)
        self.assertTrue(done["verified"])
        self.assertEqual(done["action"]["status"], "done")
        reloaded = MeetingStore(self.home, clock=lambda: 1_800_000_000.0).get(meeting["id"])["meeting"]
        self.assertEqual(next(a for a in reloaded["action_items"] if a["id"] == action_id)["status"], "done")
        self.assertEqual(self.store.actions("open")["count"], 1)
        self.store.delete(meeting["id"])
        self.assertEqual(self.store.list()["count"], 0)

    def test_validation_and_routes(self):
        with self.assertRaises(Exception):
            self.store.save({"title": "", "notes": "x"})
        with self.assertRaises(Exception):
            self.store.save({"title": "A", "date": "29-12-2026"})
        disp = Dispatcher(self.home)
        out = disp.dispatch("meetings.save", {"title": "Sync", "notes": "TODO: Send report @Ada"})
        self.assertEqual(out["actions_added"], 1)
        mid = out["meeting"]["id"]
        aid = out["meeting"]["action_items"][0]["id"]
        self.assertTrue(disp.dispatch("meetings.action_done", {"meeting_id": mid, "action_id": aid, "done": True})["verified"])
        self.assertEqual(disp.dispatch("meetings.list", {})["count"], 1)
        FeatureStore(self.home).set("K9", False)
        with self.assertRaises(Exception) as ctx:
            Dispatcher(self.home).dispatch("meetings.list", {})
        self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class PhoneK10Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.disp = Dispatcher(self.home)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()

    def tearDown(self):
        try:
            self.disp.shutdown({})
        except Exception:
            pass
        self.tmp.cleanup()

    def _request(self, method, path, body=None, token=None):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            return response.status, data
        finally:
            conn.close()

    def test_page_and_api_need_the_pairing_code_and_notes_reach_the_bridge(self):
        started = self.disp.dispatch("phone.start", {"port": self.port, "expose_lan": False})
        self.assertTrue(started["running"])
        self.assertFalse(started["expose_lan"])
        code = started["pairing_code"]
        self.assertGreaterEqual(len(code), 16)
        self.assertEqual(self.disp.dispatch("phone.status", {})["port"], self.port)

        status, page = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"JARVIS companion", page)
        self.assertNotIn(code.encode(), page)  # the code is never in the page HTML
        self.assertEqual(self._request("GET", "/api/status")[0], 401)
        self.assertEqual(self._request("GET", "/api/status", token="wrong-code-wrong-code")[0], 401)
        status, body = self._request("GET", "/api/status", token=code)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["pending_notes"], 0)

        self.assertEqual(self._request("POST", "/api/note", {"text": "Call Sam"}, token="wrong-code-wrong-code")[0], 401)
        status, body = self._request("POST", "/api/note", {"text": "Call Sam back at 4"}, token=code)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(self._request("POST", "/api/note", {"text": ""}, token=code)[0], 400)
        self.assertEqual(self._request("GET", "/nope")[0], 404)

        inbox = self.disp.dispatch("phone.inbox", {})
        self.assertEqual(inbox["count"], 1)
        self.assertEqual(inbox["notes"][0]["text"], "Call Sam back at 4")
        ack = self.disp.dispatch("phone.ack", {"ids": [inbox["notes"][0]["id"]]})
        self.assertEqual(ack["marked"], 1)
        self.assertEqual(self.disp.dispatch("phone.inbox", {})["count"], 0)

        stopped = self.disp.dispatch("phone.stop", {})
        self.assertFalse(stopped["running"])

    def test_validation_and_gate(self):
        with self.assertRaises(Exception):
            self.disp.dispatch("phone.start", {"port": 80, "expose_lan": False})
        with self.assertRaises(Exception):
            self.disp.dispatch("phone.start", {"port": self.port, "expose_lan": "yes"})
        with tempfile.TemporaryDirectory() as tmp:
            FeatureStore(tmp).set("K10", False)
            with self.assertRaises(Exception) as ctx:
                Dispatcher(Path(tmp)).dispatch("phone.status", {})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class HealthK11Tests(unittest.TestCase):
    def test_scan_finds_damaged_data_connectors_and_skills_with_fixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "schedules.json").write_text("{broken", encoding="utf-8")
            (home / "providers.json.corrupt-20261229.json").write_text("{}", encoding="utf-8")

            def fake(method, params):
                if method == "features.get":
                    return {"features": {"E2": True, "H5": True}}
                if method == "vault.status":
                    return {"ok": True, "error": ""}
                if method == "migrations.status":
                    return {"state": {"version": 3, "target": 3}, "error": ""}
                if method == "connectors.list":
                    return [{"id": "gmail", "name": "Gmail", "state": "ready"},
                            {"id": "slack", "name": "Slack", "state": "needs_auth", "detail": "token expired"}]
                if method == "skills.list":
                    return {"skills": [{"name": "good"}, {"name": "bad"}, {"name": "empty"}]}
                if method == "skills.get":
                    name = params["name"]
                    if name == "good":
                        return {"skill": {"name": "good", "steps": [{"method": "browser.click"}]}}
                    if name == "bad":
                        return {"skill": {"name": "bad", "steps": [{"method": "browser.click"}, {"method": "browser.snapshot"}]}}
                    return {"skill": {"name": "empty", "steps": []}}
                if method == "tools.list":
                    return {"browser": ["browser.click"]}
                raise AssertionError("unexpected " + method)

            result = health_scan(fake, home)
            self.assertFalse(result["healthy"])
            self.assertEqual(result["applied"], [])
            by_id = {c["id"]: c for c in result["checks"]}
            self.assertEqual(by_id["file:schedules.json"]["status"], "fail")
            self.assertIn("corrupt", by_id["file:schedules.json"]["fix"])
            self.assertEqual(by_id["damaged_files"]["status"], "info")
            self.assertEqual(by_id["connector:slack"]["status"], "warn")
            self.assertIn("Reconnect", by_id["connector:slack"]["fix"])
            self.assertEqual(by_id["skill:good"]["status"], "ok")
            self.assertEqual(by_id["skill:bad"]["status"], "warn")
            self.assertIn("browser.snapshot", by_id["skill:bad"]["detail"])
            self.assertIn("re-record", by_id["skill:bad"]["fix"])
            self.assertEqual(by_id["skill:empty"]["status"], "warn")
            self.assertEqual(len(result["fixes"]), 5)  # corrupt file, damaged copy note, slack, bad skill, empty skill
            self.assertTrue(any(f["proposal"] for f in result["fixes"]))
            self.assertEqual(result["counts"]["fail"], 1)

    def test_clean_home_is_healthy_and_route_is_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = Dispatcher(Path(tmp))
            out = disp.dispatch("health.scan", {})
            self.assertTrue(out["ok"])
            self.assertTrue(out["healthy"])
            self.assertEqual(out["counts"]["fail"], 0)
            self.assertEqual(out["applied"], [])
            self.assertIn("features", {c["id"] for c in out["checks"]})
            FeatureStore(tmp).set("K11", False)
            with self.assertRaises(Exception) as ctx:
                Dispatcher(Path(tmp)).dispatch("health.scan", {})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class UsageK12Tests(unittest.TestCase):
    def test_report_gives_success_rate_latency_and_per_task_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            store = TaskMetricStore(home, clock=lambda: 100.0)
            store.record({"label": "Send quote", "agent": "Chef", "status": "verified", "duration_s": 10, "model_calls": 2,
                          "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.01})
            store.record({"label": "Fix sheet", "agent": "Scribe", "status": "failed", "started_at": 100, "ended_at": 104,
                          "input_tokens": 20, "output_tokens": 10, "cost_usd": 0.002})
            with self.assertRaises(Exception):
                store.record({"label": "", "status": "verified"})
            with self.assertRaises(Exception):
                store.record({"label": "x", "status": "done"})
            with self.assertRaises(Exception):
                store.record({"label": "x", "status": "verified", "duration_s": -1})
            with self.assertRaises(Exception):
                store.record({"label": "x", "status": "verified", "ended_at": 20_000_000_000})
            # The C# app sends Unix epoch seconds (about 1.79e9 in 2026); those must be accepted.
            epoch = store.record({"label": "Epoch task", "agent": "Chef", "status": "completed", "started_at": 1_796_000_000.0, "ended_at": 1_796_000_003.5})
            self.assertAlmostEqual(epoch["task"]["duration_s"], 3.5, places=3)
            self.assertEqual(epoch["task"]["started_at"], 1_796_000_000.0)

            (home / "quota_state.json").write_text(json.dumps({"latency": {"openai\x1fgpt-4o": 1.25}}), encoding="utf-8")

            def fake(method, params):
                if method == "providers.quota":
                    return {"quota": [
                        {"provider_id": "openai", "key_id": "k1", "model": "gpt-4o", "requests": 8, "failed_requests": 2,
                         "input_tokens": 1000, "output_tokens": 500, "cost_usd": 0.05},
                        {"provider_id": "gemini", "key_id": "k2", "model": "gemini-2.0", "requests": 0, "failed_requests": 0,
                         "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                    ]}
                raise AssertionError("unexpected " + method)

            report = usage_report(fake, home, clock=lambda: 100.0)
            rows = {r["provider_id"]: r for r in report["providers"]["rows"]}
            self.assertEqual(rows["openai"]["success_rate"], 0.8)
            self.assertEqual(rows["openai"]["avg_latency_s"], 1.25)
            self.assertIsNone(rows["gemini"]["success_rate"])
            self.assertIsNone(rows["gemini"]["avg_latency_s"])
            self.assertEqual(report["providers"]["totals"]["success_rate"], 0.8)
            self.assertEqual(report["providers"]["totals"]["cost_usd"], 0.05)
            tasks = report["tasks"]
            self.assertEqual(tasks["count"], 3)
            self.assertEqual(tasks["success_rate"], 0.6667)  # verified + epoch, one failed
            self.assertEqual(tasks["avg_time_s"], 5.833)  # (10 + 4 + 3.5) / 3
            self.assertEqual(tasks["total_tokens"], 180)
            self.assertEqual(tasks["total_cost_usd"], 0.012)
            by_agent = {a["agent"]: a for a in tasks["by_agent"]}
            self.assertEqual(by_agent["Chef"]["success_rate"], 1.0)
            self.assertEqual(by_agent["Chef"]["tasks"], 2)  # earlier task + epoch task
            self.assertEqual(by_agent["Scribe"]["tokens"], 30)
            self.assertEqual(by_agent["Scribe"]["avg_time_s"], 4.0)
            # Route records a task too, and the report route reads it back.
            disp = Dispatcher(home)
            added = disp.dispatch("usage.record_task", {"label": "Route task", "status": "verified", "duration_s": 2})
            self.assertEqual(added["task"]["label"], "Route task")
            routed = disp.dispatch("usage.report", {})
            self.assertEqual(routed["tasks"]["count"], 4)
            self.assertEqual(routed["providers"]["rows"], [])  # no provider keys configured in this home
            FeatureStore(home).set("K12", False)
            with self.assertRaises(Exception) as ctx:
                Dispatcher(home).dispatch("usage.report", {})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class FeatureKTests(unittest.TestCase):
    def test_k_switches_are_on_and_only_h6_h7_j2_j3_stay_off(self):
        self.assertEqual(len(DEFAULT_FEATURES), 69)
        self.assertEqual(sum(1 for v in DEFAULT_FEATURES.values() if v), 67)
        self.assertEqual({k for k, v in DEFAULT_FEATURES.items() if not v}, {"J2", "J3"})
        for fid in ("K1", "K2", "K3", "K4", "K5", "K6", "K7", "K8", "K9", "K10", "K11", "K12", "K13", "K14"):
            self.assertTrue(DEFAULT_FEATURES[fid], fid)


if __name__ == "__main__":
    unittest.main()
