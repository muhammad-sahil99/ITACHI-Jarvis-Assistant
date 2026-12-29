"""Group H remainder: H6 privacy guard (excluded apps, masking, in-use indicator) and H7 app lock."""
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path

from jarvis_ai.features import DEFAULT_FEATURES, FeatureStore
from jarvis_ai.guard import DEFAULT_RULES, GuardError, PrivacyGuard
from jarvis_ai.lock import LockError, LockStore
from jarvis_ai.sidecar import Dispatcher

ROOT = Path(__file__).resolve().parents[2]


class GuardH6Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.events = []
        self.guard = PrivacyGuard(self.home, emit=lambda n, d: self.events.append((n, d)), clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_match_password_tools_and_banking_windows(self):
        rules = self.guard.rules()
        self.assertTrue(rules["enabled"])
        self.assertTrue(rules["mask_screenshots"])
        self.assertEqual(rules["rules"], DEFAULT_RULES)
        self.assertFalse((self.home / "privacy_guard.json").exists())  # reading does not write the file
        # A title alone does not match a process rule.
        self.assertIsNone(self.guard.is_excluded("KeePassXC - Vault", ""))
        self.assertEqual(self.guard.is_excluded("KeePassXC - Vault", "KeePassXC.exe"), {"pattern": "keepass", "match": "process"})
        self.assertEqual(self.guard.is_excluded("Password Manager - vault", "chrome.exe"), {"pattern": "password", "match": "title"})
        self.assertEqual(self.guard.is_excluded("App", r"C:\Program Files\Bitwarden\Bitwarden.exe"), {"pattern": "bitwarden", "match": "process"})
        self.assertEqual(self.guard.is_excluded("2FA codes", "browser.exe"), {"pattern": "2fa", "match": "title"})
        self.assertIsNone(self.guard.is_excluded("Notes - Notepad", r"C:\Windows\notepad.exe"))

    def test_excluded_app_blocks_desktop_actions(self):
        with self.assertRaises(GuardError) as ctx:
            self.guard.check_foreground({"title": "Online Banking - Example", "process": "chrome.exe"}, "desktop.click")
        self.assertEqual(ctx.exception.code, "excluded_app")
        self.assertIn("online banking", ctx.exception.message)
        self.assertIn("desktop.click", ctx.exception.message)
        with self.assertRaises(GuardError) as ctx2:
            self.guard.check_foreground({"title": "Vault", "process": "KeePassXC.exe"}, "desktop.type")
        self.assertEqual(ctx2.exception.code, "excluded_app")
        self.guard.check_foreground({"title": "Notepad", "process": "notepad.exe"}, "desktop.type")  # no error

    def test_rules_can_be_changed_and_are_validated(self):
        saved = self.guard.set_rules({"rules": [{"pattern": "Secret Notes", "match": "title"}, {"pattern": "keepass", "match": "process"}]})
        self.assertEqual(saved["rules"], [{"pattern": "secret notes", "match": "title"}, {"pattern": "keepass", "match": "process"}])
        self.assertTrue((self.home / "privacy_guard.json").exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.home / "privacy_guard.json").stat().st_mode), 0o600)
        self.assertEqual(self.guard.is_excluded("My Secret Notes", ""), {"pattern": "secret notes", "match": "title"})
        self.assertIsNone(self.guard.is_excluded("Password Manager", ""))  # replaced defaults
        for bad in ({"rules": [{"pattern": "", "match": "title"}]}, {"rules": [{"pattern": "x", "match": "window"}]},
                    {"rules": [{"pattern": "x", "match": "title"}] * 101}, {"enabled": "yes"}, {"nope": True}, {"mask_screenshots": 1}):
            with self.assertRaises(GuardError):
                self.guard.set_rules(bad)
        off = self.guard.set_rules({"enabled": False})
        self.assertFalse(off["enabled"])
        self.assertIsNone(self.guard.is_excluded("Password Manager", "keepass.exe"))
        self.guard.set_rules({"enabled": True})
        (self.home / "privacy_guard.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(GuardError):
            self.guard.rules()
        # A damaged file fails closed for actions.
        self.assertIsNotNone(self.guard.is_excluded("Anything", ""))
        with self.assertRaises(GuardError):
            self.guard.check_foreground({"title": "Anything"}, "desktop.click")

    def test_mask_rects_cover_only_excluded_windows_and_clip_to_region(self):
        windows = [
            {"title": "Password Vault", "process": "notepad.exe", "rect": {"x": 100, "y": 50, "width": 200, "height": 100}},
            {"title": "Notes", "process": "notepad.exe", "rect": {"x": 0, "y": 0, "width": 50, "height": 50}},
            {"title": "Bank", "process": "KeePassXC.exe", "rect": {"x": 300, "y": 300, "width": 100, "height": 100}},
        ]
        full = self.guard.mask_rects(windows, None)
        self.assertEqual(len(full), 2)
        self.assertEqual({m["pattern"] for m in full}, {"password", "keepass"})
        clipped = self.guard.mask_rects(windows, {"x": 250, "y": 250, "width": 200, "height": 200})
        self.assertEqual(len(clipped), 1)
        self.assertEqual({k: clipped[0][k] for k in ("x", "y", "width", "height")}, {"x": 300, "y": 300, "width": 100, "height": 100})
        self.assertEqual(self.guard.mask_rects([{"title": "Password", "rect": {"x": 900, "y": 900, "width": 50, "height": 50}}], {"x": 0, "y": 0, "width": 100, "height": 100}), [])
        self.guard.set_rules({"mask_screenshots": False})
        self.assertEqual(self.guard.mask_rects(windows, None), [])
        self.guard.set_rules({"mask_screenshots": True, "enabled": False})
        self.assertEqual(self.guard.mask_rects(windows, None), [])

    def test_screen_and_mic_indicator_tracks_use_and_emits_events(self):
        self.assertEqual(self.guard.in_use()["screen"], False)
        self.assertEqual(self.guard.in_use()["mic"], False)
        with self.guard.screen_use("desktop.click"):
            with self.guard.screen_use("desktop.type"):
                state = self.guard.in_use()
                self.assertTrue(state["screen"])
                self.assertEqual(state["screen_reasons"], ["desktop.click", "desktop.type"])
            self.assertTrue(self.guard.in_use()["screen"])  # nested outer use still active
        self.assertFalse(self.guard.in_use()["screen"])
        mic = self.guard.set_mic(True, "voice input")
        self.assertTrue(mic["mic"])
        self.assertEqual(mic["mic_reasons"], ["voice input"])
        self.assertTrue(self.guard.set_mic(False, "voice input")["mic"] is False)
        names = [n for n, _ in self.events]
        self.assertTrue(all(n == "guard.indicator" for n in names))
        self.assertGreaterEqual(len(names), 5)
        self.assertTrue(self.events[0][1]["screen"])
        self.assertFalse(self.events[-1][1]["mic"])
        with self.assertRaises(GuardError):
            self.guard.set_mic("yes")
        # With H6 off, no guard, no event.
        off = PrivacyGuard(self.home, emit=lambda n, d: self.events.append((n, d)), features=lambda _fid: False)
        self.assertIsNone(off.is_excluded("Password", "keepass.exe"))
        self.assertEqual(off.mask_rects([{"title": "Password", "rect": {"x": 0, "y": 0, "width": 10, "height": 10}}], None), [])
        with off.screen_use("desktop.click"):
            self.assertFalse(off.in_use()["screen"])

    def test_routes_and_feature_gate(self):
        disp = Dispatcher(self.home)
        status = disp.dispatch("guard.status", {})
        self.assertTrue(status["enabled"])
        self.assertFalse(status["in_use"]["screen"])
        self.assertTrue(any(r["pattern"] == "keepass" for r in status["rules"]["rules"]))
        updated = disp.dispatch("guard.rules", {"patch": {"rules": [{"pattern": "my vault", "match": "title"}]}})
        self.assertEqual(updated["rules"]["rules"], [{"pattern": "my vault", "match": "title"}])
        mic = disp.dispatch("guard.mic", {"active": True, "reason": "voice input"})
        self.assertTrue(mic["in_use"]["mic"])
        self.assertFalse(disp.dispatch("guard.mic", {"active": False})["in_use"]["mic"])
        with self.assertRaises(Exception) as bad:
            disp.dispatch("guard.mic", {"active": "true"})
        self.assertEqual(getattr(bad.exception, "code", ""), "bad_request")
        with self.assertRaises(Exception) as bad_rules:
            disp.dispatch("guard.rules", {"patch": {"rules": "nope"}})
        self.assertEqual(getattr(bad_rules.exception, "code", ""), "bad_request")
        self.assertTrue((self.home / "privacy_guard.json").exists())
        FeatureStore(self.home).set("H6", False)
        off = Dispatcher(self.home)
        for method, params in (("guard.status", {}), ("guard.rules", {}), ("guard.mic", {"active": True})):
            with self.assertRaises(Exception) as ctx:
                off.dispatch(method, params)
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")
        self.assertIsNone(off.guard.is_excluded("Password", "keepass.exe"))
        self.assertEqual(off.automation.guard, off.guard)


class LockH7Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.lock = LockStore(self.home, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def test_setup_hashes_password_and_recovery_and_unlock_works(self):
        before = self.lock.status()
        self.assertFalse(before["configured"])
        self.assertFalse(before["enabled"])
        self.assertFalse(before["windows_hello"])
        self.assertFalse(before["face"])
        with self.assertRaises(LockError) as short:
            self.lock.setup("short")
        self.assertEqual(short.exception.code, "weak_password")
        with self.assertRaises(LockError):
            self.lock.setup("          ")  # only spaces
        result = self.lock.setup("correct horse battery")
        self.assertTrue(result["status"]["enabled"])
        self.assertTrue(result["status"]["configured"])
        self.assertTrue(result["status"]["has_recovery"])
        code = result["recovery_code"]
        self.assertRegex(code, r"^[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
        self.assertTrue(result["recovery_code_shown_once"])
        raw = (self.home / "lock.json").read_text(encoding="utf-8")
        self.assertNotIn("correct horse battery", raw)
        self.assertNotIn(code.replace("-", ""), raw)
        self.assertNotIn(code, raw)
        text = raw.lower()
        self.assertNotIn("correct horse", text)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.home / "lock.json").stat().st_mode), 0o600)
        self.assertEqual(self.lock.status()["has_recovery"], True)
        with self.assertRaises(LockError) as again:
            self.lock.setup("another long password")
        self.assertEqual(again.exception.code, "exists")
        ok = self.lock.unlock("correct horse battery")
        self.assertTrue(ok["unlocked"])
        with self.assertRaises(LockError) as wrong:
            self.lock.unlock("wrong password!!")
        self.assertEqual(wrong.exception.code, "bad_password")
        self.assertEqual(self.lock.status()["failed_attempts"], 1)
        self.lock.unlock("correct horse battery")
        self.assertEqual(self.lock.status()["failed_attempts"], 0)

    def test_five_wrong_attempts_pause_even_the_right_password(self):
        self.lock.setup("correct horse battery")
        for i in range(4):
            with self.assertRaises(LockError) as ctx:
                self.lock.unlock("wrong password!!")
            self.assertEqual(ctx.exception.code, "bad_password")
            self.assertIn(f"{4 - i} attempt(s) left", ctx.exception.message)
        with self.assertRaises(LockError) as fifth:
            self.lock.unlock("wrong password!!")
        self.assertEqual(fifth.exception.code, "locked")
        self.assertIn("60 seconds", fifth.exception.message)
        status = self.lock.status()
        self.assertTrue(status["locked"])
        self.assertEqual(status["retry_after_s"], 60)
        with self.assertRaises(LockError) as during:
            self.lock.unlock("correct horse battery")
        self.assertEqual(during.exception.code, "locked")
        self.now += 61
        self.assertFalse(self.lock.status()["locked"])
        self.lock.unlock("correct horse battery")
        self.assertEqual(self.lock.status()["failed_attempts"], 0)

    def test_recovery_rotates_the_code_and_works_without_dashes_or_case(self):
        code = self.lock.setup("correct horse battery")["recovery_code"]
        with self.assertRaises(LockError) as wrong:
            self.lock.recover("AAAA-BBBB-CCCC-DDDD", "new long password")
        self.assertEqual(wrong.exception.code, "bad_password")
        loose = code.replace("-", "").lower()
        result = self.lock.recover(loose, "new long password")
        self.assertTrue(result["unlocked"])
        new_code = result["recovery_code"]
        self.assertNotEqual(new_code, code)
        with self.assertRaises(LockError):
            self.lock.recover(code, "another long password")  # old code is dead
        with self.assertRaises(LockError) as old_pw:
            self.lock.unlock("correct horse battery")
        self.assertEqual(old_pw.exception.code, "bad_password")
        self.lock.unlock("new long password")
        rotated = self.lock.recover(new_code, "third long password")
        self.assertNotEqual(rotated["recovery_code"], new_code)
        self.lock.unlock("third long password")

    def test_change_disable_and_enable(self):
        self.lock.setup("correct horse battery")
        with self.assertRaises(LockError) as wrong:
            self.lock.change("wrong password!!", "new long password")
        self.assertEqual(wrong.exception.code, "bad_password")
        with self.assertRaises(LockError) as weak:
            self.lock.change("correct horse battery", "short")
        self.assertEqual(weak.exception.code, "weak_password")
        self.lock.change("correct horse battery", "new long password")
        self.lock.unlock("new long password")
        with self.assertRaises(LockError) as wrong_off:
            self.lock.disable("correct horse battery")
        self.assertEqual(wrong_off.exception.code, "bad_password")
        self.assertTrue(self.lock.status()["enabled"])
        off = self.lock.disable("new long password")
        self.assertTrue(off["was_enabled"])
        self.assertFalse(off["status"]["enabled"])
        self.assertFalse(off["status"]["configured"])
        raw = json.loads((self.home / "lock.json").read_text(encoding="utf-8"))
        self.assertNotIn("password_hash", raw)
        self.assertNotIn("recovery_hash", raw)
        with self.assertRaises(LockError) as locked:
            self.lock.unlock("new long password")
        self.assertEqual(locked.exception.code, "not_configured")
        with self.assertRaises(LockError) as no_setup:
            self.lock.enable()
        self.assertEqual(no_setup.exception.code, "not_configured")
        self.lock.setup("fresh long password", recovery_code="MY-OWN-RECOVERY-CODE-22")
        self.assertEqual(self.lock.status()["enabled"], True)
        self.lock.recover("my own recovery code 22", "another long password")
        self.lock.unlock("another long password")
        self.lock.disable("another long password")
        self.lock.setup("fresh long password")
        self.lock.disable("fresh long password")
        self.lock.setup("fresh long password")
        self.assertTrue(self.lock.status()["enabled"])

    def test_damaged_file_and_routes(self):
        disp = Dispatcher(self.home)
        self.assertFalse(disp.dispatch("lock.status", {})["configured"])
        with self.assertRaises(Exception) as weak:
            disp.dispatch("lock.setup", {"password": "short"})
        self.assertEqual(getattr(weak.exception, "code", ""), "weak_password")
        setup = disp.dispatch("lock.setup", {"password": "correct horse battery"})
        code = setup["recovery_code"]
        with self.assertRaises(Exception) as wrong:
            disp.dispatch("lock.unlock", {"password": "wrong password!!"})
        self.assertEqual(getattr(wrong.exception, "code", ""), "bad_password")
        self.assertTrue(disp.dispatch("lock.unlock", {"password": "correct horse battery"})["unlocked"])
        self.assertTrue(disp.dispatch("lock.change", {"current": "correct horse battery", "new_password": "new long password"})["ok"])
        recovered = disp.dispatch("lock.recover", {"recovery_code": code, "new_password": "third long password"})
        self.assertTrue(recovered["ok"])
        self.assertNotEqual(recovered["recovery_code"], code)
        self.assertFalse(disp.dispatch("lock.disable", {"password": "third long password"})["status"]["configured"])
        disp.dispatch("lock.setup", {"password": "fresh long password"})
        self.assertTrue(disp.dispatch("lock.disable", {"password": "fresh long password"})["ok"])
        status_text = json.dumps(disp.dispatch("lock.status", {}))
        for secret_field in ("password_hash", "password_salt", "recovery_hash", "recovery_salt"):
            self.assertNotIn(secret_field, status_text)
        (self.home / "lock.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(LockError):
            self.lock.status()
        with self.assertRaises(Exception) as bad_file:
            disp.dispatch("lock.status", {})
        self.assertEqual(getattr(bad_file.exception, "code", ""), "bad_request")
        FeatureStore(self.home).set("H7", False)
        off = Dispatcher(self.home)
        self.assertFalse(off.dispatch("lock.status", {})["enabled_feature"])
        for method, params in (("lock.setup", {"password": "correct horse battery"}), ("lock.unlock", {"password": "x"}),
                               ("lock.change", {}), ("lock.recover", {}), ("lock.disable", {}), ("lock.enable", {})):
            with self.assertRaises(Exception) as ctx:
                off.dispatch(method, params)
            self.assertEqual(getattr(ctx.exception, "code", ""), "feature_disabled")


class FeatureRemainderTests(unittest.TestCase):
    def test_h6_and_h7_are_on_and_only_j2_and_j3_stay_off(self):
        self.assertEqual(len(DEFAULT_FEATURES), 67)
        self.assertEqual(sum(1 for v in DEFAULT_FEATURES.values() if v), 65)
        self.assertEqual({k for k, v in DEFAULT_FEATURES.items() if not v}, {"J2", "J3"})
        self.assertTrue(DEFAULT_FEATURES["H6"])
        self.assertTrue(DEFAULT_FEATURES["H7"])

    def test_health_scan_covers_the_new_data_files(self):
        source = (ROOT / "python" / "jarvis_ai" / "health.py").read_text(encoding="utf-8")
        self.assertIn("privacy_guard.json", source)
        self.assertIn("lock.json", source)

    def test_guard_is_wired_into_automation_and_the_app(self):
        service = (ROOT / "python" / "jarvis_ai" / "automation" / "service.py").read_text(encoding="utf-8")
        self.assertIn("self.guard = guard", service)
        self.assertIn("check_foreground", service)
        self.assertIn("mask_rects", service)
        self.assertIn("screen_use", service)
        desktop = (ROOT / "python" / "jarvis_ai" / "automation" / "desktop_win.py").read_text(encoding="utf-8")
        self.assertIn("mask_rects", desktop)
        self.assertIn("BLACKNESS", desktop)
        self.assertIn("_process_name", desktop)
        main = (ROOT / "src" / "Jarvis.App" / "MainForm.cs").read_text(encoding="utf-8")
        self.assertIn("guard.indicator", main)
        self.assertIn("guard.status", main)
        voice = (ROOT / "src" / "Jarvis.App" / "VoiceController.cs").read_text(encoding="utf-8")
        self.assertIn("guard.mic", voice)
        program = (ROOT / "src" / "Jarvis.App" / "Program.cs").read_text(encoding="utf-8")
        self.assertIn("EnsureUnlocked", program)
        self.assertIn("lock.status", program)
        self.assertIn("LockDialog", program)


if __name__ == "__main__":
    unittest.main()
