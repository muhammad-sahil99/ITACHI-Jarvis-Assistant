"""Group J host checks: J4 consent and policy docs, J6 benchmark harness (J5 is in C#)."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from jarvis_ai.benchmark import GOAL_RATE, BenchmarkRunner, TaskResult
from jarvis_ai.features import FeatureStore
from jarvis_ai.privacy import POLICY_VERSION, ConsentStore, PrivacyError
from jarvis_ai.sidecar import Dispatcher

ROOT = Path(__file__).resolve().parents[2]


class ConsentJ4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_accept_persists_and_reports_current_version(self):
        store = ConsentStore(self.home)
        before = store.status()
        self.assertFalse(before["accepted"])
        self.assertFalse(before["current"])
        self.assertEqual(before["policy_version"], POLICY_VERSION)
        self.assertEqual(before["documents"], {"privacy": "PRIVACY.md", "terms": "TERMS.md"})

        after = store.accept("Ada")
        self.assertTrue(after["accepted"])
        self.assertTrue(after["current"])
        self.assertEqual(after["accepted_by"], "Ada")
        self.assertTrue(after["accepted_at"])
        self.assertTrue((self.home / "privacy.json").exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.home / "privacy.json").stat().st_mode), 0o600)
        # A new store on the same home reads the saved record.
        self.assertTrue(ConsentStore(self.home).status()["current"])

    def test_old_version_is_not_current_and_withdraw_clears_consent(self):
        store = ConsentStore(self.home)
        store.accept("Ada")
        raw = json.loads((self.home / "privacy.json").read_text(encoding="utf-8"))
        raw["policy_version"] = "0"
        (self.home / "privacy.json").write_text(json.dumps(raw), encoding="utf-8")
        old = store.status()
        self.assertTrue(old["accepted"])
        self.assertFalse(old["current"])  # consent for an older policy is not enough
        self.assertTrue(store.accept("Ada")["current"])
        gone = store.withdraw()
        self.assertFalse(gone["accepted"])
        self.assertTrue(gone["withdrawn_at"])
        self.assertFalse(ConsentStore(self.home).status()["current"])

    def test_bad_input_is_rejected_not_guessed(self):
        store = ConsentStore(self.home)
        with self.assertRaises(PrivacyError):
            store.accept("x" * 121)
        (self.home / "privacy.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(PrivacyError):
            store.status()

    def test_documents_exist_and_match_the_policy_version(self):
        for name in ("PRIVACY.md", "TERMS.md"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn(f"Version {POLICY_VERSION}", text, name)
            self.assertIn("not legal advice", text, name)
            self.assertGreater(len(text), 600, name)
        privacy = (ROOT / "PRIVACY.md").read_text(encoding="utf-8")
        self.assertIn("%LOCALAPPDATA%\\Jarvis", privacy)
        self.assertIn("no telemetry", privacy)
        self.assertIn("privacy.withdraw", privacy)


class PrivacyRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sidecar_routes_gate_on_j4(self):
        disp = Dispatcher(self.home)
        status = disp.dispatch("privacy.status", {})
        self.assertTrue(status["enabled"])
        self.assertFalse(status["accepted"])
        out = disp.dispatch("privacy.accept", {"name": "Ada"})
        self.assertTrue(out["accepted"])
        self.assertTrue(out["current"])
        self.assertTrue(disp.dispatch("privacy.status", {})["accepted"])
        self.assertFalse(disp.dispatch("privacy.withdraw", {})["accepted"])

        FeatureStore(self.home).set("J4", False)
        off = Dispatcher(self.home)
        self.assertFalse(off.dispatch("privacy.status", {})["enabled"])
        for method in ("privacy.accept", "privacy.withdraw"):
            with self.assertRaises(Exception) as ctx:
                off.dispatch(method, {"name": "Ada"})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class BenchmarkJ6Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_benchmark_runs_real_tasks_and_counts_verified(self):
        disp = Dispatcher(self.home)
        report = disp.dispatch("benchmark.run", {})
        self.assertTrue(report["ok"])
        self.assertEqual(report["goal_rate"], GOAL_RATE)
        ids = [r["id"] for r in report["results"]]
        self.assertEqual(ids, ["file.roundtrip", "file.search", "terminal.echo", "skill.save", "holo.panel", "hardware.read"])
        by_id = {r["id"]: r for r in report["results"]}
        for task_id in ("file.roundtrip", "file.search", "terminal.echo", "skill.save", "holo.panel"):
            self.assertEqual(by_id[task_id]["status"], "verified", f"{task_id}: {by_id[task_id]}")
            self.assertTrue(by_id[task_id]["checks"])
        self.assertIn(by_id["hardware.read"]["status"], ("verified", "failed"))
        self.assertEqual(report["total"], 6)
        self.assertEqual(report["verified"] + report["failed"], report["total"])
        self.assertAlmostEqual(report["completion_rate"], report["verified"] / report["total"], places=4)
        self.assertEqual(report["meets_goal"], report["completion_rate"] >= GOAL_RATE)
        # No test skill or temp work left behind.
        listed = disp.dispatch("skills.list", {})
        self.assertFalse(any(str(s.get("name", "")).startswith("bench-probe-") for s in listed["skills"]))
        # The run is saved and listed.
        history = disp.dispatch("benchmark.list", {})
        self.assertEqual(history["count"], 1)
        self.assertEqual(history["runs"][0]["completion_rate"], report["completion_rate"])
        saved = json.loads((self.home / "benchmarks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(saved["runs"]), 1)

    def test_benchmark_skips_hardware_when_i1_is_off(self):
        FeatureStore(self.home).set("I1", False)
        report = Dispatcher(self.home).dispatch("benchmark.run", {})
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["total"], 5)
        hw = next(r for r in report["results"] if r["id"] == "hardware.read")
        self.assertEqual(hw["status"], "skipped")
        self.assertIn("I1", hw["detail"])

    def test_failed_read_back_is_counted_as_failure_not_success(self):
        def fake_dispatch(method, params):
            if method == "features.get":
                return {"features": {"I1": False}}
            if method == "automation.execute":
                return {"ok": True, "method": params.get("method")}
            if method == "automation.verify":
                return {"verified": False, "checks": [{"name": "content_matches", "ok": False}]}
            if method == "skills.record":
                return {"ok": True}
            if method == "skills.get":
                return {"skill": {"steps": [{"method": "desktop.click"}]}}  # wrong read-back
            if method == "skills.list":
                return {"skills": []}
            if method == "holo.show":
                return {"panel": {"id": "p1", "title": "Something else"}}
            if method == "holo.list":
                return {"panels": []}
            return {"ok": True, "count": 0}

        report = BenchmarkRunner(fake_dispatch, home=self.home).run()
        self.assertEqual(report["verified"], 0)
        self.assertEqual(report["failed"], 5)
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["completion_rate"], 0.0)
        self.assertFalse(report["meets_goal"])

    def test_goal_needs_seventy_percent(self):
        def failing(*_args, **_kwargs):
            raise RuntimeError("simulated tool error")

        runner = BenchmarkRunner(Dispatcher(self.home).dispatch, home=self.home)
        runner._task_file_write = failing  # type: ignore[method-assign]
        runner._task_terminal_echo = failing  # type: ignore[method-assign]
        report = runner.run()
        self.assertEqual(report["failed"], 2)
        self.assertEqual(report["total"], 6)
        self.assertEqual(report["verified"], 4)
        self.assertAlmostEqual(report["completion_rate"], 4 / 6, places=4)
        self.assertFalse(report["meets_goal"])
        detail = next(r for r in report["results"] if r["id"] == "file.roundtrip")
        self.assertIn("simulated tool error", detail["detail"])

    def test_benchmark_route_gates_on_j6_and_keeps_last_runs_only(self):
        disp = Dispatcher(self.home)
        runner = BenchmarkRunner(disp.dispatch, home=self.home)
        runner._save_run({"ran_at": "x", "completion_rate": 1.0})
        for i in range(12):
            runner._save_run({"ran_at": str(i), "completion_rate": 1.0})
        runs = disp.dispatch("benchmark.list", {})["runs"]
        self.assertEqual(len(runs), 10)
        self.assertEqual(runs[-1]["ran_at"], "11")

        FeatureStore(self.home).set("J6", False)
        off = Dispatcher(self.home)
        for method in ("benchmark.run", "benchmark.list"):
            with self.assertRaises(Exception) as ctx:
                off.dispatch(method, {})
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


if __name__ == "__main__":
    unittest.main()
