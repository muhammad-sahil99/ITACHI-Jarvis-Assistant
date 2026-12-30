"""Phase 0 checks: feature switches, data migration version and the real tool list."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis_ai import migrations
from jarvis_ai.features import DEFAULT_FEATURES, FeatureError, FeatureStore
from jarvis_ai.migrations import DATA_VERSION, MigrationError, run_migrations
from jarvis_ai.sidecar import Dispatcher


class FeatureStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = FeatureStore(self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_match_the_audit(self):
        self.assertEqual(len(DEFAULT_FEATURES), 69)
        self.assertEqual(sum(1 for v in DEFAULT_FEATURES.values() if v), 67)  # all groups built; H6/H7 now on
        self.assertEqual(sum(1 for v in DEFAULT_FEATURES.values() if not v), 2)  # J2 (needs a certificate), J3 (needs a cloud service)
        self.assertTrue(DEFAULT_FEATURES["C1"])
        self.assertTrue(DEFAULT_FEATURES["A4"])
        self.assertTrue(DEFAULT_FEATURES["E2"])
        self.assertTrue(DEFAULT_FEATURES["F3"])  # F group built
        self.assertTrue(DEFAULT_FEATURES["I1"])  # I group built
        self.assertTrue(DEFAULT_FEATURES["I2"])
        self.assertTrue(DEFAULT_FEATURES["J4"])  # J group: consent, checkpoints, benchmark
        self.assertTrue(DEFAULT_FEATURES["J5"])
        self.assertTrue(DEFAULT_FEATURES["J6"])
        self.assertFalse(DEFAULT_FEATURES["J2"])  # signing needs a certificate
        self.assertFalse(DEFAULT_FEATURES["J3"])  # no SaaS backend
        self.assertTrue(DEFAULT_FEATURES["K1"])  # K group built
        self.assertTrue(DEFAULT_FEATURES["K4"])
        self.assertTrue(DEFAULT_FEATURES["K8"])
        self.assertTrue(DEFAULT_FEATURES["K12"])
        self.assertTrue(DEFAULT_FEATURES["K13"])  # OpenSkydive background input
        self.assertTrue(DEFAULT_FEATURES["K14"])  # local Windows speech
        self.assertEqual(self.store.load(), DEFAULT_FEATURES)
        self.assertFalse(self.store.path.exists())  # reading does not create the file

    def test_set_persists_and_reloads(self):
        result = self.store.set("a4", True)
        self.assertTrue(result["A4"])
        self.assertTrue(self.store.path.exists())
        self.assertTrue(FeatureStore(self.home).is_enabled("A4"))
        saved = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 1)
        self.assertTrue(saved["features"]["A4"])
        self.assertFalse(saved["features"]["J2"])  # other switches keep their defaults
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        self.store.set("A4", False)
        self.assertFalse(FeatureStore(self.home).is_enabled("A4"))

    def test_unknown_switch_and_bad_value_are_rejected(self):
        with self.assertRaises(FeatureError):
            self.store.set("Z99", True)
        with self.assertRaises(FeatureError):
            self.store.set("A4", "yes")  # type: ignore[arg-type]

    def test_bad_file_is_reported_not_silently_reset(self):
        self.home.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(FeatureError):
            self.store.load()
        self.store.path.write_text('{"features": []}', encoding="utf-8")
        with self.assertRaises(FeatureError):
            self.store.load()

    def test_ensure_writes_missing_switches_and_keeps_user_values(self):
        self.store.set("A4", True)
        raw = json.loads(self.store.path.read_text(encoding="utf-8"))
        # Simulate an older file that lacks most switches.
        raw["features"] = {"A4": True, "H6": False}
        self.store.path.write_text(json.dumps(raw), encoding="utf-8")
        merged = self.store.ensure()
        self.assertTrue(merged["A4"])
        self.assertTrue(merged["C1"])  # default filled in
        self.assertTrue(FeatureStore(self.home).is_enabled("A4"))
        saved = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["features"]), 69)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_home_migrates_once(self):
        self.assertEqual(DATA_VERSION, 2)
        first = run_migrations(self.home)
        self.assertTrue(first["migrated"])
        self.assertEqual(first["version"], DATA_VERSION)
        state = json.loads((self.home / "data_version.json").read_text(encoding="utf-8"))
        self.assertEqual(state["version"], DATA_VERSION)
        self.assertTrue((self.home / "features.json").exists())
        self.assertIsNone(state["history"][0]["backup"])  # nothing to back up on a clean home
        second = run_migrations(self.home)
        self.assertFalse(second["migrated"])
        self.assertEqual(second["steps"], [])

    def test_newer_data_is_not_downgraded(self):
        (self.home / "data_version.json").write_text(json.dumps({"version": 99}), encoding="utf-8")
        result = run_migrations(self.home)
        self.assertEqual(result["version"], 99)
        self.assertFalse(result["migrated"])
        self.assertFalse((self.home / "features.json").exists())

    def test_old_providers_file_is_backed_up_then_normalized(self):
        self.home.mkdir(parents=True, exist_ok=True)
        old = {
            "version": 1,
            "providers": [
                {"id": "freellmapi", "keys": ["plain-key-value-123456"]},
                {"id": "my_local", "type": "openai_compatible", "base_url": "http://localhost:9000/v1"},
            ],
        }
        providers = self.home / "providers.json"
        original = json.dumps(old)
        providers.write_text(original, encoding="utf-8")
        result = run_migrations(self.home)
        self.assertTrue(result["migrated"])
        backup_name = result["steps"][0]["backup"]
        self.assertTrue(backup_name)
        backup_dir = self.home / "backups" / backup_name
        self.assertTrue(backup_dir.is_dir())
        # H5 is on: the backup exists during the step, then secret-bearing copies are scrubbed.
        self.assertFalse((backup_dir / "providers.json").exists())
        for path in (self.home / "backups").rglob("*"):
            if path.is_file():
                self.assertNotIn("plain-key-value-123456", path.read_text(encoding="utf-8", errors="ignore"))
        clean = json.loads(providers.read_text(encoding="utf-8"))
        free = next(p for p in clean["providers"] if p["id"] == "freellmapi")
        self.assertIsInstance(free["keys"][0], dict)
        # H5 is on by default: migration v2 moves the key into the vault; the file keeps a reference.
        self.assertNotIn("value", free["keys"][0])
        self.assertIn("vault_ref", free["keys"][0])
        self.assertNotIn("plain-key-value-123456", providers.read_text(encoding="utf-8"))
        self.assertIn("my_local", [p["id"] for p in clean["providers"]])  # unknown providers kept
        self.assertIn("gemini", [p["id"] for p in clean["providers"]])
        # A second run changes nothing and writes no new backup folder.
        backups = sorted((self.home / "backups").iterdir())
        again = run_migrations(self.home)
        self.assertFalse(again["migrated"])
        self.assertEqual(sorted((self.home / "backups").iterdir()), backups)

    def test_failed_step_restores_previous_data(self):
        self.home.mkdir(parents=True, exist_ok=True)
        original = '{"version": 1, "providers": []}'
        (self.home / "providers.json").write_text(original, encoding="utf-8")

        def broken(home: Path) -> None:
            (home / "providers.json").write_text("half written", encoding="utf-8")
            (home / "features.json").write_text("{}", encoding="utf-8")
            raise RuntimeError("boom")

        with mock.patch.object(migrations, "MIGRATIONS", [(1, "broken step", broken)]):
            with self.assertRaises(MigrationError):
                run_migrations(self.home)
        self.assertEqual((self.home / "providers.json").read_text(encoding="utf-8"), original)
        self.assertFalse((self.home / "features.json").exists())  # file created by the step is removed
        self.assertFalse((self.home / "data_version.json").exists())  # old version kept

    def test_invalid_providers_json_keeps_file_and_version(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "providers.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(MigrationError):
            run_migrations(self.home)
        self.assertEqual((self.home / "providers.json").read_text(encoding="utf-8"), "{broken")
        self.assertFalse((self.home / "data_version.json").exists())


class SidecarFoundationRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.disp = Dispatcher(self.home)

    def tearDown(self):
        self.disp.shutdown({})
        self.tmp.cleanup()

    def test_startup_runs_migration_and_reports_it(self):
        info = self.disp.dispatch("system.info", {})
        self.assertEqual(info["data_version"], DATA_VERSION)
        status = self.disp.dispatch("migrations.status", {})
        self.assertEqual(status["state"]["version"], DATA_VERSION)
        self.assertEqual(status["error"], "")
        self.assertTrue((self.home / "features.json").exists())

    def test_features_routes(self):
        out = self.disp.dispatch("features.get", {})
        self.assertEqual(out["version"], 1)
        self.assertEqual(len(out["features"]), 69)
        self.assertTrue(out["features"]["A4"])
        self.assertTrue(out["features"]["E2"])
        self.assertTrue(out["features"]["F3"])
        out = self.disp.dispatch("features.set", {"feature_id": "J2", "enabled": True})
        self.assertTrue(out["features"]["J2"])
        self.assertTrue(FeatureStore(self.home).is_enabled("J2"))
        with self.assertRaises(Exception) as bad_id:
            self.disp.dispatch("features.set", {"feature_id": "nope", "enabled": True})
        self.assertEqual(getattr(bad_id.exception, "code", ""), "bad_request")
        with self.assertRaises(Exception) as bad_value:
            self.disp.dispatch("features.set", {"feature_id": "A4", "enabled": "yes"})
        self.assertEqual(getattr(bad_value.exception, "code", ""), "bad_request")

    def test_tools_list_matches_real_methods(self):
        tools = self.disp.dispatch("tools.list", {})
        browser = set(tools["browser"])
        desktop = set(tools["desktop"])
        # Names the old prompt used that never existed must be gone.
        for wrong in ("browser.snapshot", "browser.wait_for", "browser.find", "desktop.focus_window"):
            self.assertNotIn(wrong, browser | desktop)
        # Real names are present.
        for real in ("browser.open_tab", "browser.read", "browser.diagnose", "browser.dom_click", "browser.parallel", "browser.list_tabs", "browser.close_tab"):
            self.assertIn(real, browser)
        for real in ("browser.hover", "browser.drag", "browser.check", "browser.upload", "browser.canvas_click", "browser.extract_table", "browser.extract_list", "browser.extract_paginated", "browser.watch_add", "browser.network", "browser.target_plan", "browser.open_window", "browser.tab_group", "browser.history", "browser.bookmarks", "browser.zoom", "browser.downloads", "browser.claim_tab", "browser.release_tab"):
            self.assertIn(real, browser)
        for real in ("desktop.observe", "desktop.focus", "desktop.screenshot", "desktop.right_click", "desktop.list_windows", "desktop.launch", "desktop.uia_tree", "desktop.uia_invoke", "desktop.uia_type", "desktop.dialogs", "desktop.dialog_answer"):
            self.assertIn(real, desktop)
        self.assertIn("browser.screenshot", browser)
        self.assertEqual(set(tools["terminal"]), {"terminal.start", "terminal.run", "terminal.read", "terminal.list", "terminal.stop"})
        self.assertEqual(set(tools["file"]), {"file.read", "file.write", "file.edit", "file.copy", "file.move", "file.rename", "file.delete", "file.list", "file.search"})
        self.assertEqual(set(tools["office"]), {"office.word", "office.excel", "office.powerpoint", "office.outlook", "office.access"})
        self.assertEqual(tools["ai"], ["ai.vision"])
        self.assertEqual(tools["skills"], ["skill.run", "skill.record", "skill.list"])
        whatsapp = set(tools["connectors"]["whatsapp"])
        self.assertEqual(whatsapp, {f"connector.whatsapp.{a}" for a in ("open_chat", "read_chat", "send_message", "make_voice_call", "answer_call", "decline_call", "hang_up")})
        notion = set(tools["connectors"]["notion"])
        self.assertIn("connector.notion.create_page", notion)
        self.assertIn("connector.notion.retrieve_page", notion)
        self.assertIn("connector.slack.send_message", tools["connectors"]["slack"])
        self.assertIn("connector.trello.create_card", tools["connectors"]["trello"])
        self.assertIn("connector.telegram.send_message", tools["connectors"]["telegram"])
        self.assertEqual(tools["memory"], ["memory.remember", "memory.forget"])
        # Unknown browser and desktop actions are rejected by dispatch without guessing.
        for method in ("browser.snapshot", "desktop.focus_window", "terminal.nope"):
            with self.assertRaises(Exception) as err:
                self.disp.dispatch("automation.execute", {"method": method, "args": {}})
            self.assertEqual(getattr(err.exception, "code", ""), "unknown_action")


if __name__ == "__main__":
    unittest.main()
