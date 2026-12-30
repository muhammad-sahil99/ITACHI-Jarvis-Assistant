"""Group B (browser) checks that need no Chromium: pacing, exports, targeting and gating."""
import csv
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from jarvis_ai.automation import guard, tables, targeting
from jarvis_ai.automation.pacing import PacingTable, parse_retry_after
from jarvis_ai.automation.service import ActionError, AutomationService
from jarvis_ai.sidecar import Dispatcher


class PacingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_is_one_second_and_config_changes_it(self):
        table = PacingTable(self.home)
        self.assertEqual(table.min_interval("example.com"), 1.0)
        self.assertEqual(table.wait_needed("example.com", 100.0), 0.0)
        table.note_action("example.com", 100.0)
        self.assertAlmostEqual(table.wait_needed("example.com", 100.25), 0.75)
        self.assertEqual(table.wait_needed("example.com", 102.0), 0.0)

        (self.home / "pacing.json").write_text(json.dumps({
            "default": {"min_interval_s": 0.5},
            "sites": {"shop.example.com": {"min_interval_s": 3}},
        }), encoding="utf-8")
        table = PacingTable(self.home)
        self.assertEqual(table.min_interval("other.org"), 0.5)
        self.assertEqual(table.min_interval("shop.example.com"), 3.0)
        self.assertEqual(table.min_interval("www.shop.example.com"), 3.0)
        self.assertEqual(table.min_interval("notshop.example.com"), 0.5)

    def test_bad_pacing_file_keeps_defaults(self):
        (self.home / "pacing.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(PacingTable(self.home).min_interval("example.com"), 1.0)
        (self.home / "pacing.json").write_text(json.dumps({"default": {"min_interval_s": "fast"}}), encoding="utf-8")
        self.assertEqual(PacingTable(self.home).min_interval("example.com"), 1.0)

    def test_fast_timing_is_allowed_only_for_sites_with_the_default_pace_and_no_cooldown(self):
        table = PacingTable(self.home)
        self.assertTrue(table.allows_fast("example.com", 100.0))
        self.assertFalse(table.allows_fast("", 100.0))
        table.note_response("slow.example", 429, "30", 100.0)
        self.assertFalse(table.allows_fast("slow.example", 101.0))
        self.assertTrue(table.allows_fast("slow.example", 131.0))
        (self.home / "pacing.json").write_text(json.dumps({"sites": {"careful.example": {"min_interval_s": 3}}}), encoding="utf-8")
        self.assertFalse(PacingTable(self.home).allows_fast("www.careful.example", 100.0))
        self.assertTrue(PacingTable(self.home).allows_fast("other.example", 100.0))

    def test_429_and_503_set_a_cooldown_from_retry_after(self):
        table = PacingTable(self.home)
        self.assertEqual(table.note_response("site.test", 404, "7", 100.0), 0.0)
        self.assertEqual(table.cooldown_left("site.test", 100.0), 0.0)
        self.assertEqual(table.note_response("site.test", 429, "7", 100.0), 7.0)
        self.assertAlmostEqual(table.cooldown_left("site.test", 103.0), 4.0)
        self.assertEqual(table.cooldown_left("site.test", 108.0), 0.0)
        # Retry-After is clamped to 5..300 seconds.
        self.assertEqual(parse_retry_after("1"), 5.0)
        self.assertEqual(parse_retry_after("9999"), 300.0)
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 30.0)
        self.assertEqual(table.note_response("other.test", 503, "", 100.0), 30.0)


class GuardTests(unittest.TestCase):
    def test_challenge_phrases_are_detected(self):
        self.assertEqual(guard.challenge_kind("Please verify you are human to continue"), "robot_check")
        self.assertEqual(guard.challenge_kind("Complete the security check"), "robot_check")
        self.assertIsNone(guard.challenge_kind("Normal product page with a captioned photo"))
        self.assertEqual(guard.challenge_kind("Type the captcha"), "robot_check")

    def test_snapshot_ignores_extra_spaces_and_limits_size(self):
        self.assertEqual(guard.snapshot_text(" a  b\n c "), "a b c")
        self.assertFalse(guard.snapshot_changed("a  b", "a b"))
        self.assertTrue(guard.snapshot_changed("price 10", "price 11"))
        self.assertLessEqual(len(guard.snapshot_text("x" * 50000)), 12000)

    def test_safe_file_name_has_no_folder_or_control_characters(self):
        self.assertEqual(guard.safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(guard.safe_filename("C:\\Users\\me\\report.pdf"), "report.pdf")
        self.assertEqual(guard.safe_filename("bad\x00name\n.txt"), "bad_name_.txt")
        self.assertEqual(guard.safe_filename("", "download"), "download")
        long_name = guard.safe_filename("a" * 200 + ".xlsx")
        self.assertLessEqual(len(long_name), 80)
        self.assertTrue(long_name.endswith(".xlsx"))


class TableExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_validate_rows_cleans_cells_and_pads_short_rows(self):
        rows = tables.validate_rows([[" Name ", "Qty"], ["Apple", " 2 ", ""], [], [None, 3]])
        self.assertEqual(rows, [["Name", "Qty"], ["Apple", "2"], ["", "3"]])
        with self.assertRaises(ValueError):
            tables.validate_rows([["x" * 20] * 51])
        with self.assertRaises(ValueError):
            tables.validate_rows([[str(i)] for i in range(1001)])
        with self.assertRaises(ValueError):
            tables.validate_rows(["not a row"])  # type: ignore[list-item]

    def test_csv_export_round_trips_and_paths_stay_in_exports(self):
        rows = [["Name", "Note"], ["Apple", "a,b"], ["Pear", 'say "hi"']]
        path = tables.export_path(self.home, "../../Prices / 2026", "csv")
        self.assertEqual(path.parent, self.home / "exports")
        self.assertNotIn("..", path.name)
        tables.write_csv(path, rows)
        with path.open(encoding="utf-8", newline="") as handle:
            self.assertEqual(list(csv.reader(handle)), rows)
        other = tables.export_path(self.home, "../../Prices / 2026", "csv")
        self.assertNotEqual(other, path)

    def test_xlsx_is_a_real_zip_with_inline_cell_text(self):
        path = tables.export_path(self.home, "Prices", "xlsx")
        tables.write_xlsx(path, [["Name", "Qty"], ["Apple & Pear", "2"], ["<tag>", "3"]])
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/worksheets/sheet1.xml", names)
            sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn('r="A1"', sheet)
            self.assertIn('r="B3"', sheet)
            self.assertIn("Apple &amp; Pear", sheet)
            self.assertIn("&lt;tag&gt;", sheet)


class TargetingTests(unittest.TestCase):
    def test_full_order_runs_api_skill_dom_network_vision_input_ask(self):
        plan = targeting.build_plan(
            host="app.slack.com", name="Send",
            api={"connector": "slack", "method": "connector.slack.send_message"},
            skill={"skill_id": "s1"},
            dom={"role": "button", "x": 12, "y": 34},
            network=[{"method": "POST", "path": "/api/chat"}],
            fallback_point={"x": 100, "y": 200},
            vision=True,
        )
        self.assertEqual([s["step"] for s in plan["order"]], ["api", "skill", "dom", "network", "vision", "input", "ask"])
        self.assertEqual(plan["order"][3]["requests"][0]["path"], "/api/chat")
        self.assertEqual(plan["order"][5]["point"], {"x": 100.0, "y": 200.0})
        self.assertEqual(plan["skipped"], [])

    def test_vision_off_and_bad_points_are_skipped(self):
        plan = targeting.build_plan(name="Go", dom=None, fallback_point={"x": 5000, "y": 1})
        steps = [s["step"] for s in plan["order"]]
        self.assertEqual(steps, ["ask"])
        skipped = {s["step"]: s["reason"] for s in plan["skipped"]}
        self.assertIn("Vision is off", skipped["vision"])
        self.assertIn("No fallback point", skipped["input"])
        self.assertIn("API", skipped["api"])
        self.assertIn("saved skill", skipped["skill"])

    def test_security_check_skips_dom_network_input_and_asks_the_user(self):
        plan = targeting.build_plan(
            challenge={"kind": "captcha"}, dom={"role": "button", "x": 1, "y": 2},
            network=[{"path": "/x"}], fallback_point={"x": 5, "y": 5}, vision=True,
        )
        self.assertEqual([s["step"] for s in plan["order"]], ["ask"])
        self.assertIn("security check", plan["order"][0]["reason"])
        reasons = {s["step"]: s["reason"] for s in plan["skipped"]}
        self.assertIn("Blocked", reasons["dom"])
        self.assertIn("Blocked", reasons["input"])


class _FakeBrowser:
    def __init__(self):
        self.calls = []

    def execute(self, op):
        self.calls.append(op["op"])
        if op["op"] == "probe":
            return {
                "tab_id": "tab-1", "url": "https://app.slack.com/client", "title": "Slack",
                "challenge": None, "dom": {"role": "button", "x": 10, "y": 20, "width": 4, "height": 4},
                "network": [{"method": "POST", "host": "app.slack.com", "path": "/api/chat", "status": 200, "type": "fetch"}],
            }
        if op["op"] == "extract_table":
            return {"ok": True, "method": "browser.extract_table", "table": "Prices", "rows": [["Name", "Qty"], ["Apple", "2"]]}
        if op["op"] == "extract_list":
            return {"ok": True, "method": "browser.extract_list", "items": ["Apple", "Banana"]}
        raise AssertionError(op["op"])


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "skills.json").write_text(json.dumps({"skills": [
            {"id": "price-check", "name": "Send", "site": "slack.com", "steps": [{"method": "browser.click"}]},
        ]}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _service(self, fake, api=None):
        from types import SimpleNamespace

        fake_disp = SimpleNamespace(home=self.home)
        service = AutomationService(
            self.home, features=lambda _fid: True,
            api_lookup=(lambda host, hint: api),
            skill_lookup=lambda host, name: Dispatcher._skill_lookup(fake_disp, host, name),
        )
        service.browser = lambda *a, **k: fake  # type: ignore[assignment]
        return service

    def test_target_plan_calls_probe_and_orders_api_skill_dom_network_ask(self):
        fake = _FakeBrowser()
        service = self._service(fake, api={"connector": "slack", "method": "connector.slack.send_message", "actions": ["send_message"]})
        out = service.execute("browser.target_plan", {"tab_id": "tab-1", "name": "Send", "fallback_point": {"x": 5, "y": 6}})
        self.assertEqual(fake.calls, ["probe"])
        self.assertEqual([s["step"] for s in out["order"]], ["api", "skill", "dom", "network", "input", "ask"])
        self.assertEqual(out["order"][0]["method"], "connector.slack.send_message")
        self.assertEqual(out["order"][1]["skill_id"], "price-check")
        self.assertEqual(out["order"][2]["method"], "browser.click")
        self.assertEqual(out["order"][4]["point"], {"x": 5.0, "y": 6.0})
        skipped = {s["step"]: s["reason"] for s in out["skipped"]}
        self.assertIn("Vision is off", skipped["vision"])

    def test_extract_table_exports_csv_and_xlsx_and_rejects_unknown_format(self):
        service = self._service(_FakeBrowser())
        rows = service.execute("browser.extract_table", {"tab_id": "tab-1"})
        self.assertEqual(rows["rows"][0], ["Name", "Qty"])
        self.assertNotIn("file", rows)
        csv_out = service.execute("browser.extract_table", {"tab_id": "tab-1", "format": "csv"})
        self.assertTrue(csv_out["file"].endswith(".csv"))
        self.assertIn("Apple,2", Path(csv_out["file"]).read_text(encoding="utf-8").replace("\r\n", "\n"))
        xlsx_out = service.execute("browser.extract_table", {"tab_id": "tab-1", "format": "xlsx"})
        self.assertTrue(zipfile.is_zipfile(xlsx_out["file"]))
        self.assertEqual(xlsx_out["exported_rows"], 2)
        with self.assertRaises(ActionError) as bad:
            service.execute("browser.extract_table", {"tab_id": "tab-1", "format": "pdf"})
        self.assertEqual(bad.exception.code, "bad_request")

    def test_extract_list_can_be_exported_as_csv(self):
        service = self._service(_FakeBrowser())
        out = service.execute("browser.extract_list", {"tab_id": "tab-1", "format": "csv"})
        self.assertIn("Apple", Path(out["file"]).read_text(encoding="utf-8"))

    def test_fast_timing_is_passed_to_a_safe_site_and_rejected_on_a_paced_site(self):
        class TimingBrowser:
            def __init__(self, host="safe.example"):
                self.host = host
                self.ops = []

            def tab_host(self, tab_id):
                return self.host

            def execute(self, op):
                self.ops.append(op)
                return {"ok": True, "method": "browser.click"}

        fake = TimingBrowser()
        service = self._service(fake)
        service.execute("browser.click", {"tab_id": "tab-1", "name": "Go"})
        self.assertEqual(fake.ops[-1]["timing"], "normal")
        self.assertNotIn("timing", fake.ops[-1]["args"])
        service.execute("browser.click", {"tab_id": "tab-1", "name": "Go", "timing": "fast"})
        self.assertEqual(fake.ops[-1]["timing"], "fast")
        service.execute("browser.open_tab", {"url": "https://other.example/", "timing": "fast"})
        self.assertEqual(fake.ops[-1]["timing"], "fast")
        with self.assertRaises(ActionError) as bad:
            service.execute("browser.click", {"tab_id": "tab-1", "name": "Go", "timing": "turbo"})
        self.assertEqual(bad.exception.code, "bad_request")

        # A 429 cooldown or a stricter pacing.json rule forces normal timing.
        service._pacing_table().note_response("safe.example", 429, "30", __import__("time").time())
        with self.assertRaises(ActionError) as limited:
            service.execute("browser.click", {"tab_id": "tab-1", "name": "Go", "timing": "fast"})
        self.assertEqual(limited.exception.code, "rate_limited")
        (self.home / "pacing.json").write_text(json.dumps({"sites": {"safe.example": {"min_interval_s": 3}}}), encoding="utf-8")
        service._pacing = PacingTable(self.home)
        with self.assertRaises(ActionError) as paced:
            service.execute("browser.click", {"tab_id": "tab-1", "name": "Go", "timing": "fast"})
        self.assertEqual(paced.exception.code, "rate_limited")

        # Fast timing needs a known site, and the B7 switch.
        unknown = TimingBrowser(host="")
        service._pacing = None
        service.browser = lambda *a, **k: unknown  # type: ignore[assignment]
        with self.assertRaises(ActionError) as nohost:
            service.execute("browser.click", {"tab_id": "tab-1", "name": "Go", "timing": "fast"})
        self.assertEqual(nohost.exception.code, "bad_request")
        off = AutomationService(self.home, features=lambda fid: fid != "B7")
        off.browser = lambda *a, **k: fake  # type: ignore[assignment]
        with self.assertRaises(ActionError) as disabled:
            off.execute("browser.click", {"tab_id": "tab-1", "name": "Go", "timing": "fast"})
        self.assertEqual(disabled.exception.code, "feature_disabled")

    def test_parallel_batch_takes_one_timing_and_rejects_step_overrides(self):
        class ParallelBrowser:
            def __init__(self):
                self.batches = []

            def tab_host(self, tab_id):
                return "safe.example"

            def run_parallel(self, ops, max_concurrency=4, timeout=150.0):
                self.batches.append(ops)
                return [{"ok": True} for _ in ops]

        fake = ParallelBrowser()
        service = self._service(fake)
        service.execute("browser.parallel", {"tab_id": "tab-1", "ops": [{"op": "read", "args": {"tab_id": "tab-1"}}], "timing": "fast"})
        self.assertEqual(fake.batches[-1][0]["timing"], "fast")
        with self.assertRaises(ActionError) as bad:
            service.execute("browser.parallel", {"tab_id": "tab-1", "ops": [{"op": "read", "args": {"tab_id": "tab-1"}, "timing": "fast"}]})
        self.assertEqual(bad.exception.code, "bad_request")


class GatingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "skills.json").write_text(json.dumps({"skills": [
            {"id": "price-check", "name": "Send", "site": "slack.com", "steps": [{"method": "browser.click"}]},
        ]}), encoding="utf-8")
        self.disp = Dispatcher(self.home)

    def tearDown(self):
        self.disp.shutdown({})
        self.tmp.cleanup()

    def test_switches_gate_new_ops_and_tools_list(self):
        tools = set(self.disp.dispatch("tools.list", {})["browser"])
        for name in ("browser.extract_table", "browser.watch_add", "browser.upload", "browser.target_plan", "browser.open_window", "browser.claim_tab"):
            self.assertIn(name, tools)
        self.disp.dispatch("features.set", {"feature_id": "B4", "enabled": False})
        self.disp.dispatch("features.set", {"feature_id": "B5", "enabled": False})
        self.disp.dispatch("features.set", {"feature_id": "B3", "enabled": False})
        tools = set(self.disp.dispatch("tools.list", {})["browser"])
        for name in ("browser.extract_table", "browser.watch_add", "browser.upload"):
            self.assertNotIn(name, tools)
        self.assertIn("browser.click", tools)
        for method in ("browser.extract_table", "browser.watch_add", "browser.upload"):
            with self.assertRaises(Exception) as err:
                self.disp.dispatch("automation.execute", {"method": method, "args": {"tab_id": "tab-1", "name": "Go"}})
            self.assertEqual(getattr(err.exception, "code", ""), "feature_disabled", method)

    def test_api_lookup_uses_only_connected_api_connectors(self):
        self.assertIsNone(self.disp._api_lookup("app.slack.com", None))

        class FakeConn:
            actions = ["send_message"]

            def status(self):
                class S:
                    state = "ready"
                return S()

        fake = FakeConn()
        self.disp.connectors.api["slack"] = fake  # type: ignore[assignment]
        self.disp.connectors._all["slack"] = fake  # type: ignore[assignment]
        found = self.disp._api_lookup("app.slack.com", {"connector": "slack", "action": "send_message"})
        self.assertEqual(found["method"], "connector.slack.send_message")
        self.assertIsNone(self.disp._api_lookup("app.slack.com", {"connector": "slack", "action": "delete_all"}))
        self.assertIsNone(self.disp._api_lookup("example.org", None))

    def test_skill_lookup_reads_skills_json(self):
        found = self.disp._skill_lookup("www.slack.com", "send")
        self.assertEqual(found["skill_id"], "price-check")
        self.assertEqual(found["steps"], 1)
        self.assertIsNone(self.disp._skill_lookup("example.org", "Send"))
        self.assertIsNone(self.disp._skill_lookup("slack.com", "Other name"))


if __name__ == "__main__":
    unittest.main()
