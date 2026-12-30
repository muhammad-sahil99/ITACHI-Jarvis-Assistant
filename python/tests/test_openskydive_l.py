"""Group L (K13, K14): techniques adapted from OpenSkydive-Windows (MIT).

K13 background desktop input: PostMessage clicks, typing, keys and wheel to a
target window without moving the mouse or taking focus, the self-activation
focus guard, and UIA Value-pattern fill with read-back.
K14 local speech-to-text: the Windows System.Speech helper, its argument rules,
confidence gate and error mapping.
"""
import base64
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from jarvis_ai.automation.background import (
    BackgroundError,
    BackgroundInput,
    ES_PASSWORD,
    WM_CHAR,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDBLCLK,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MOUSEWHEEL,
    WM_RBUTTONDOWN,
    WM_RBUTTONUP,
    is_edit_class,
    make_lparam,
    utf16_units,
)
from jarvis_ai.automation.service import ActionError, AutomationService
from jarvis_ai.automation.uia import UiaClient, UiaError, clean_role, parse_output
from jarvis_ai.features import FeatureStore
from jarvis_ai.local_speech import (
    LocalSpeech,
    LocalSpeechError,
    build_payload,
    parse_speech_output,
)
from jarvis_ai.sidecar import Dispatcher

ROOT = 10
EDIT = 11
PASSWORD = 12
MAIN = 20
PREV = 30


class FakeWin32:
    """Records posted messages so the message logic can be checked on Linux."""

    def __init__(self):
        self.bounds_ = {"x": 0, "y": 0, "width": 1000, "height": 1000}
        self.posts = []
        self.client_offsets = {}
        self.children = {}
        self.classes = {ROOT: "Main", MAIN: "Main", PREV: "Code", EDIT: "Edit", PASSWORD: "Edit"}
        self.styles = {PASSWORD: ES_PASSWORD}
        self.pw = {}
        self.fg = PREV
        self.visible = {PREV: True}
        self.tick = 5
        self.post_ok = True
        self.activate_to = None
        self.tick_after = None
        self.focus_calls = []

    def bounds(self):
        return self.bounds_

    def foreground(self):
        return self.fg

    def last_input_tick(self):
        return self.tick

    def is_visible(self, hwnd):
        return self.visible.get(hwnd, False)

    def same_process(self, a, b):
        return a == b or {a, b} in ({MAIN, ROOT}, {PREV, ROOT})

    def set_foreground(self, hwnd):
        self.focus_calls.append(hwnd)
        self.fg = hwnd

    def screen_to_client(self, hwnd, x, y):
        dx, dy = self.client_offsets.get(hwnd, (0, 0))
        return x - dx, y - dy

    def child_at(self, hwnd, cx, cy):
        return self.children.get((hwnd, cx, cy), 0)

    def class_name(self, hwnd):
        return self.classes.get(hwnd, "")

    def style(self, hwnd):
        return self.styles.get(hwnd, 0)

    def password_char(self, hwnd):
        return self.pw.get(hwnd, 0)

    def post(self, hwnd, msg, wparam, lparam):
        if not self.post_ok:
            return False
        self.posts.append((hwnd, msg, wparam, lparam))
        if self.activate_to is not None:
            self.fg = self.activate_to
            self.activate_to = None
        if self.tick_after is not None:
            self.tick = self.tick_after
        return True


def no_sleep(_seconds):
    return None


class BackgroundHelpersTests(unittest.TestCase):
    def test_lparam_and_utf16_and_edit_classes(self):
        self.assertEqual(make_lparam(400, 200), (200 << 16) | 400)
        self.assertEqual(make_lparam(-1, -1), 0xFFFFFFFF)
        self.assertEqual(utf16_units("A"), [65])
        self.assertEqual(utf16_units("😀"), [0xD83D, 0xDE00])  # one character, two code units
        self.assertEqual(utf16_units("ok"), [111, 107])
        for name in ("Edit", "RichEdit20W", "WindowsForms10.EDIT.app", "TextBox", "Scintilla"):
            self.assertTrue(is_edit_class(name), name)
        for name in ("Button", "Chrome_WidgetWin_1", ""):
            self.assertFalse(is_edit_class(name), name)

    def test_non_windows_refuses_without_an_api(self):
        if os.name == "nt":
            self.skipTest("this check is for a non-Windows host")
        with self.assertRaises(BackgroundError) as err:
            BackgroundInput(sleep=no_sleep).click(ROOT, 500, 500)
        self.assertEqual(err.exception.code, "unsupported_platform")


class BackgroundClickTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeWin32()
        self.bg = BackgroundInput(api=self.api, sleep=no_sleep)

    def test_left_click_posts_down_and_up_to_the_child_with_client_coordinates(self):
        self.api.client_offsets[EDIT] = (100, 50)
        self.api.children[(ROOT, 500, 250)] = EDIT
        out = self.bg.click(ROOT, 500, 250)
        self.assertEqual(out["dispatch"], "win32_post_click")
        self.assertEqual((out["x"], out["y"]), (500, 250))
        lp = make_lparam(400, 200)
        self.assertEqual(self.api.posts, [(EDIT, WM_LBUTTONDOWN, 1, lp), (EDIT, WM_LBUTTONUP, 0, lp)])
        self.assertEqual(self.api.focus_calls, [])
        self.assertEqual(self.api.fg, PREV)
        self.assertNotIn("app_self_activated", out)

    def test_click_on_the_window_itself_uses_the_root_window(self):
        out = self.bg.click(ROOT, 500, 500)
        self.assertEqual(out["dispatch"], "win32_post_click")
        self.assertEqual([p[0] for p in self.api.posts], [ROOT, ROOT])

    def test_right_click_and_double_click(self):
        out = self.bg.click(ROOT, 500, 500, button="right")
        self.assertEqual(out["dispatch"], "win32_post_rightclick")
        self.assertEqual([(p[1], p[2]) for p in self.api.posts], [(WM_RBUTTONDOWN, 2), (WM_RBUTTONUP, 0)])
        self.api.posts.clear()
        out = self.bg.click(ROOT, 500, 500, double=True)
        self.assertEqual(out["dispatch"], "win32_post_doubleclick")
        self.assertEqual([p[1] for p in self.api.posts], [WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_LBUTTONUP])

    def test_self_activated_window_gives_the_foreground_back(self):
        # The target (MAIN) activates itself while the user did nothing.
        self.api.fg = PREV
        self.api.activate_to = MAIN
        out = self.bg.click(MAIN, 500, 500)
        self.assertTrue(out["app_self_activated"])
        self.assertTrue(out["focus_restored"])
        self.assertEqual(self.api.focus_calls, [PREV])
        self.assertEqual(self.api.fg, PREV)

    def test_user_activity_during_the_action_is_never_fought(self):
        self.api.activate_to = MAIN
        self.api.tick_after = 6  # the user typed or moved the mouse
        out = self.bg.click(MAIN, 500, 500)
        self.assertNotIn("app_self_activated", out)
        self.assertEqual(self.api.focus_calls, [])

    def test_invisible_previous_window_is_not_restored(self):
        self.api.visible[PREV] = False
        self.api.activate_to = MAIN
        out = self.bg.click(MAIN, 500, 500)
        self.assertNotIn("app_self_activated", out)
        self.assertEqual(self.api.focus_calls, [])

    def test_errors(self):
        with self.assertRaises(BackgroundError) as err:
            self.bg.click(ROOT, 1001, 500)
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(BackgroundError) as err:
            self.bg.click(ROOT, 500, 500, button="middle")
        self.assertEqual(err.exception.code, "bad_request")
        self.api.post_ok = False
        with self.assertRaises(BackgroundError) as err:
            self.bg.click(ROOT, 500, 500)
        self.assertEqual(err.exception.code, "window_gone")


class BackgroundTypeKeyScrollTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeWin32()
        self.api.client_offsets[EDIT] = (10, 10)
        self.api.children[(ROOT, 100, 100)] = EDIT
        self.bg = BackgroundInput(api=self.api, sleep=no_sleep)

    def test_type_posts_one_wm_char_per_utf16_unit(self):
        out = self.bg.type(ROOT, 100, 100, "Hi😀")
        self.assertEqual(out["dispatch"], "win32_post_char")
        self.assertEqual(out["chars"], 3)
        self.assertEqual(out["units"], 4)
        self.assertEqual(out["field_hwnd"], EDIT)
        self.assertEqual([(p[0], p[1], p[2]) for p in self.api.posts],
                         [(EDIT, WM_CHAR, ord("H")), (EDIT, WM_CHAR, ord("i")), (EDIT, WM_CHAR, 0xD83D), (EDIT, WM_CHAR, 0xDE00)])

    def test_type_refuses_password_fields_by_style_and_by_password_char(self):
        api = FakeWin32()
        bg = BackgroundInput(api=api, sleep=no_sleep)
        api.children[(ROOT, 500, 500)] = PASSWORD
        with self.assertRaises(BackgroundError) as err:
            bg.type(ROOT, 500, 500, "secret")
        self.assertEqual(err.exception.code, "password_blocked")
        api.styles.clear()
        api.pw[PASSWORD] = 0x25  # '*'
        with self.assertRaises(BackgroundError) as err:
            bg.type(ROOT, 500, 500, "secret")
        self.assertEqual(err.exception.code, "password_blocked")
        self.assertEqual(api.posts, [])

    def test_type_needs_a_text_field_and_valid_text(self):
        with self.assertRaises(BackgroundError) as err:
            self.bg.type(ROOT, 500, 500, "hello")  # the point is the window itself
        self.assertEqual(err.exception.code, "no_field")
        for bad in ("", "a\x00b", "x" * 10001, None, 5):
            with self.assertRaises(BackgroundError) as err:
                self.bg.type(ROOT, 100, 100, bad)
            self.assertEqual(err.exception.code, "bad_text")
        self.assertEqual(self.api.posts, [])

    def test_key_enter_on_an_edit_field_posts_keydown_char_keyup(self):
        out = self.bg.key(ROOT, "enter", x=100, y=100)
        self.assertEqual(out["dispatch"], "win32_post_key")
        self.assertEqual([(p[0], p[1], p[2]) for p in self.api.posts],
                         [(EDIT, WM_KEYDOWN, 0x0D), (EDIT, WM_CHAR, 0x0D), (EDIT, WM_KEYUP, 0x0D)])
        self.assertEqual(self.api.posts[-1][3], 1)

    def test_key_single_key_on_root_and_refusals(self):
        out = self.bg.key(ROOT, "f5")
        self.assertEqual(out["key"], "f5")
        self.assertEqual([(p[1], p[2]) for p in self.api.posts], [(WM_KEYDOWN, 0x74), (WM_KEYUP, 0x74)])
        for bad in ("ctrl+c", "alt+f4", "shift", "nope", ""):
            with self.assertRaises(BackgroundError) as err:
                self.bg.key(ROOT, bad)
            self.assertEqual(err.exception.code, "bad_keys", bad)
        with self.assertRaises(BackgroundError) as err:
            self.bg.key(ROOT, "enter")  # no text field point
        self.assertEqual(err.exception.code, "bad_keys")

    def test_scroll_posts_the_wheel_message_with_signed_delta_and_screen_point(self):
        out = self.bg.scroll(ROOT, 500, 500, -2)
        self.assertEqual(out["dispatch"], "win32_post_wheel")
        self.assertEqual(out["notches"], -2)
        msg = self.api.posts[0]
        self.assertEqual(msg[1], WM_MOUSEWHEEL)
        self.assertEqual(msg[2], ((-240 & 0xFFFFFFFF) << 16) & 0xFFFFFFFF)
        self.assertEqual(msg[3], make_lparam(500, 500))
        out = self.bg.scroll(ROOT, 500, 500, 100)
        self.assertEqual(out["notches"], 30)  # clamped to 30 notches
        self.assertEqual(self.api.posts[1][2], ((3600) << 16) & 0xFFFFFFFF)
        for bad in (0, "x", None):
            with self.assertRaises(BackgroundError) as err:
                self.bg.scroll(ROOT, 500, 500, bad)
            self.assertEqual(err.exception.code, "bad_request")


class FakeDesktop:
    def __init__(self):
        self.windows = [{"hwnd": MAIN, "title": "Notes", "class_name": "Notepad", "pid": 5}]
        self.foreground_ = {"hwnd": ROOT, "title": "Editor", "class_name": "Code", "pid": 6}
        self.bounds_ = {"x": 0, "y": 0, "width": 1000, "height": 1000}
        self.clicks = []
        self.fg_calls = 0

    def bounds(self):
        return self.bounds_

    def foreground(self):
        self.fg_calls += 1
        return self.foreground_

    def list_windows(self, include_untitled=False):
        return list(self.windows)

    def click_grid(self, x, y, button="left", clicks=1):
        self.clicks.append((x, y, button, clicks))
        return {"x": 5, "y": 6}


class FakeBackground:
    def __init__(self):
        self.calls = []
        self.fail_click = False

    def click(self, hwnd, x, y, button="left", double=False):
        if self.fail_click:
            raise BackgroundError("no_field", "No field under the point.")
        self.calls.append(("click", hwnd, x, y, button, double))
        return {"dispatch": "win32_post_click", "x": 100, "y": 100}

    def type(self, hwnd, x, y, text):
        self.calls.append(("type", hwnd, x, y, text))
        return {"dispatch": "win32_post_char", "chars": len(text), "units": len(text), "field_hwnd": 77}

    def key(self, hwnd, key, x=None, y=None):
        self.calls.append(("key", hwnd, key, x, y))
        return {"dispatch": "win32_post_key", "key": key}

    def scroll(self, hwnd, x, y, notches):
        self.calls.append(("scroll", hwnd, x, y, notches))
        return {"dispatch": "win32_post_wheel", "notches": notches, "x": 100, "y": 100}


class FakeUia:
    def __init__(self):
        self.calls = []

    def set_value(self, hwnd, name, text, role=None, index=0):
        self.calls.append((hwnd, name, text, role, index))
        if name == "Password":
            raise UiaError("password_blocked", "Password fields are never filled automatically.")
        if name == "Locked":
            raise UiaError("read_only", "The field is read-only.")
        if name == "Other":
            raise UiaError("typed_value_mismatch", "The text read back from the field does not match what was sent.")
        return {"role": "Edit", "name": name, "value": text}

    def invoke(self, hwnd, name, role=None, index=0):
        return {"done": "none", "info": {"role": "Button", "name": name, "bounds": {"x": 100, "y": 200, "width": 80, "height": 40}}}


class BackgroundServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.enabled = {"K13", "A2"}
        self.service = AutomationService(self.home, features=lambda fid: fid in self.enabled)
        self.desktop = FakeDesktop()
        self.bg = FakeBackground()
        self.uia = FakeUia()
        self.service._desktop = self.desktop
        self.service._background = self.bg
        self.service._uia = self.uia

    def tearDown(self):
        self.tmp.cleanup()

    def run_op(self, method, args):
        return self.service.execute("desktop." + method, args)

    def test_bg_click_targets_the_window_and_never_moves_the_mouse(self):
        out = self.run_op("bg_click", {"hwnd": MAIN, "x": 100, "y": 200})
        self.assertEqual(out["method"], "desktop.bg_click")
        self.assertEqual(out["dispatch"], "win32_post_click")
        self.assertEqual(out["hwnd"], MAIN)
        self.assertFalse(out["verified"])
        self.assertIn("not checked", out["read_back"])
        self.assertEqual(self.bg.calls, [("click", MAIN, 100.0, 200.0, "left", False)])
        self.assertEqual(self.desktop.clicks, [])  # no physical click
        self.assertEqual(self.desktop.fg_calls, 0)  # the foreground window was not even read

    def test_bg_click_double_and_scroll_and_key(self):
        out = self.run_op("bg_click", {"hwnd": MAIN, "x": 10, "y": 20, "button": "right", "clicks": 2})
        self.assertEqual(self.bg.calls[-1], ("click", MAIN, 10.0, 20.0, "right", True))
        out = self.run_op("bg_scroll", {"hwnd": MAIN, "notches": -3})
        self.assertEqual(out["notches"], -3)
        out = self.run_op("bg_key", {"hwnd": MAIN, "key": "f5"})
        self.assertEqual(out["key"], "f5")
        out = self.run_op("bg_key", {"hwnd": MAIN, "key": "enter", "x": 5, "y": 6})
        self.assertEqual(self.bg.calls[-1], ("key", MAIN, "enter", 5.0, 6.0))

    def test_bg_type_by_field_name_uses_uia_value_and_is_verified(self):
        out = self.run_op("bg_type", {"hwnd": MAIN, "name": "Note", "text": "hello world"})
        self.assertEqual(out["dispatch"], "uia_value")
        self.assertTrue(out["verified"])
        self.assertEqual(out["value"], "hello world")
        self.assertEqual(self.uia.calls, [(MAIN, "Note", "hello world", None, 0)])
        self.assertEqual(self.bg.calls, [])

    def test_bg_type_by_point_posts_characters_and_says_it_is_not_checked(self):
        out = self.run_op("bg_type", {"hwnd": MAIN, "x": 30, "y": 40, "text": "abc"})
        self.assertEqual(out["dispatch"], "win32_post_char")
        self.assertFalse(out["verified"])
        self.assertIn("not checked", out["read_back"])
        self.assertEqual(self.bg.calls, [("type", MAIN, 30.0, 40.0, "abc")])

    def test_bg_type_problems_become_clear_errors(self):
        for args, code in (
            ({"hwnd": MAIN, "name": "Password", "text": "x"}, "password_blocked"),
            ({"hwnd": MAIN, "name": "Locked", "text": "x"}, "read_only"),
            ({"hwnd": MAIN, "name": "Other", "text": "x"}, "typed_value_mismatch"),
        ):
            with self.assertRaises(ActionError) as err:
                self.run_op("bg_type", args)
            self.assertEqual(err.exception.code, code)
        with self.assertRaises(ActionError) as err:
            self.run_op("bg_type", {"hwnd": MAIN, "name": "Note", "text": 5})
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(ActionError) as err:
            self.run_op("bg_type", {"hwnd": MAIN, "x": 5, "y": 5})  # no text
        self.assertEqual(err.exception.code, "bad_request")

    def test_k13_off_blocks_every_background_operation(self):
        self.enabled.clear()
        for method in ("bg_click", "bg_type", "bg_key", "bg_scroll"):
            with self.assertRaises(ActionError) as err:
                self.run_op(method, {"hwnd": MAIN, "text": "x", "key": "f5"})
            self.assertEqual(err.exception.code, "feature_disabled", method)
        self.assertEqual(self.bg.calls, [])
        self.assertEqual(self.uia.calls, [])

    def test_uia_invoke_falls_back_to_a_background_click_when_k13_is_on(self):
        out = self.run_op("uia_invoke", {"hwnd": MAIN, "name": "Save"})
        self.assertEqual(out["action"], "bg_click")
        self.assertEqual(self.desktop.clicks, [])
        self.assertEqual(self.bg.calls[-1][0], "click")
        self.assertEqual(self.bg.calls[-1][1], MAIN)
        # With K13 off (or when the background click fails) the physical click is used as before.
        self.enabled.discard("K13")
        self.bg.fail_click = True
        out = self.run_op("uia_invoke", {"hwnd": MAIN, "name": "Save"})
        self.assertEqual(out["action"], "click")
        self.assertEqual(len(self.desktop.clicks), 1)
        self.enabled.add("K13")
        out = self.run_op("uia_invoke", {"hwnd": MAIN, "name": "Save"})
        self.assertEqual(out["action"], "click")
        self.assertEqual(len(self.desktop.clicks), 2)

    def test_background_ops_are_listed_for_tools_under_k13(self):
        from jarvis_ai.automation.service import DESKTOP_OPS, DESKTOP_OP_FEATURES

        for op in ("bg_click", "bg_type", "bg_key", "bg_scroll"):
            self.assertIn(op, DESKTOP_OPS)
            self.assertEqual(DESKTOP_OP_FEATURES[op], "K13")


class UiaSetValueTests(unittest.TestCase):
    def test_set_value_parses_result_and_checks_read_back(self):
        client = UiaClient()
        results = []

        def fake_run(payload):
            results.append(payload)
            if payload["name"] == "Password":
                return {"ok": True, "found": True, "done": "password_blocked", "info": {"password": True, "value": ""}}
            if payload["name"] == "Locked":
                return {"ok": True, "found": True, "done": "read_only", "info": {"value": "x"}}
            if payload["name"] == "Button":
                return {"ok": True, "found": True, "done": "none", "info": {"value": None}}
            if payload["name"] == "Mismatch":
                return {"ok": True, "found": True, "done": "value", "info": {"value": "other"}}
            text = payload["text"]
            return {"ok": True, "found": True, "done": "value", "info": {"value": text.replace("\n", "\r\n")}}

        client._run = fake_run
        info = client.set_value(20, "Note", "line1\nline2")
        self.assertEqual(info["value"], "line1\r\nline2")
        self.assertEqual(results[0]["action"], "set")
        self.assertEqual(clean_role(None), "")
        for name, code in (("Password", "password_blocked"), ("Locked", "read_only"), ("Button", "no_value_pattern"), ("Mismatch", "typed_value_mismatch")):
            with self.assertRaises(UiaError) as err:
                client.set_value(20, name, "x")
            self.assertEqual(err.exception.code, code, name)
        with self.assertRaises(UiaError) as err:
            client.set_value(20, "Note", "a\x00b")
        self.assertEqual(err.exception.code, "bad_text")
        with self.assertRaises(UiaError) as err:
            client.set_value(20, "Note", "x" * 10001)
        self.assertEqual(err.exception.code, "bad_text")

    def test_password_flag_is_parsed_and_script_has_the_set_action(self):
        parsed = parse_output(json.dumps({"ok": True, "info": {"password": True}}))
        self.assertTrue(parsed["info"]["password"])
        script = UiaClient._run.__doc__ or ""
        source = Path(__file__).resolve().parents[1] / "jarvis_ai" / "automation" / "uia.py"
        text = source.read_text(encoding="utf-8")
        self.assertIn("$action -eq 'set'", text)
        self.assertIn("ValuePattern", text)
        self.assertIn("password = [bool]$r.IsPassword", text)
        self.assertIn("$after.value = $full", text)


class FakeRunner:
    def __init__(self, stdout="", error=None):
        self.stdout = stdout
        self.error = error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(argv, 0, self.stdout, "")


class LocalSpeechTests(unittest.TestCase):
    def run_listen(self, stdout="", **kwargs):
        runner = FakeRunner(stdout=stdout)
        speech = LocalSpeech(platform_name="nt", runner=runner, timeout=12.0)
        return speech, runner, speech.listen(**kwargs)

    def test_heard_request_with_good_confidence_is_accepted(self):
        speech, runner, out = self.run_listen(
            json.dumps({"ok": True, "heard": True, "text": "  open   Business ", "confidence": 0.93, "culture": "en-US"}),
            seconds=5, commands=["open business", "stop"],
        )
        self.assertTrue(out["heard"])
        self.assertTrue(out["accepted"])
        self.assertEqual(out["text"], "open Business")
        self.assertEqual(out["confidence"], 0.93)
        self.assertEqual(out["engine"], "windows-system-speech")
        self.assertEqual(out["method"] if "method" in out else "windows-system-speech", "windows-system-speech")
        argv, kwargs = runner.calls[0]
        self.assertEqual(argv[0], "powershell.exe")
        self.assertIn("-STA", argv)
        script = base64.b64decode(argv[-1]).decode("utf-16-le")
        self.assertIn("System.Speech", script)
        self.assertIn("EndSilenceTimeout", script)
        self.assertIn("SetInputToDefaultAudioDevice", script)
        self.assertIn("Recognize(", script)
        payload = json.loads(kwargs["input"])
        self.assertEqual(payload["seconds"], 5.0)
        self.assertEqual(payload["commands"], ["open business", "stop"])
        self.assertEqual(payload["end_silence_ms"], 430)
        self.assertEqual(payload["end_silence_ambiguous_ms"], 770)
        self.assertEqual(kwargs["timeout"], 12.0)

    def test_low_confidence_is_not_accepted(self):
        _, _, out = self.run_listen(json.dumps({"ok": True, "heard": True, "text": "maybe", "confidence": 0.4}))
        self.assertTrue(out["heard"])
        self.assertFalse(out["accepted"])
        _, _, out = self.run_listen(json.dumps({"ok": True, "heard": True, "text": "maybe", "confidence": 0.4}), min_confidence=0.3)
        self.assertTrue(out["accepted"])

    def test_nothing_heard_is_a_normal_empty_result(self):
        _, _, out = self.run_listen(json.dumps({"ok": True, "heard": False, "culture": "en-US"}))
        self.assertTrue(out["ok"])
        self.assertFalse(out["heard"])
        self.assertFalse(out["accepted"])
        self.assertEqual(out["text"], "")
        self.assertEqual(out["confidence"], 0.0)

    def test_helper_errors_are_clear(self):
        with self.assertRaises(LocalSpeechError) as err:
            self.run_listen(json.dumps({"ok": False, "code": "no_recognizer", "error": "No Windows speech recognizer for en-US is installed."}))
        self.assertEqual(err.exception.code, "no_recognizer")
        with self.assertRaises(LocalSpeechError) as err:
            self.run_listen(json.dumps({"ok": False, "code": "weird", "error": "x"}))
        self.assertEqual(err.exception.code, "speech_failed")
        with self.assertRaises(LocalSpeechError) as err:
            self.run_listen("not json at all")
        self.assertEqual(err.exception.code, "speech_failed")

    def test_process_problems_are_mapped(self):
        runner = FakeRunner(error=subprocess.TimeoutExpired(["powershell.exe"], 12.0))
        with self.assertRaises(LocalSpeechError) as err:
            LocalSpeech(platform_name="nt", runner=runner).listen()
        self.assertEqual(err.exception.code, "speech_timeout")
        runner = FakeRunner(error=FileNotFoundError("powershell.exe"))
        with self.assertRaises(LocalSpeechError) as err:
            LocalSpeech(platform_name="nt", runner=runner).listen()
        self.assertEqual(err.exception.code, "speech_unavailable")
        runner = FakeRunner(error=OSError("boom"))
        with self.assertRaises(LocalSpeechError) as err:
            LocalSpeech(platform_name="nt", runner=runner).listen()
        self.assertEqual(err.exception.code, "speech_failed")

    def test_non_windows_and_bad_arguments_refuse_before_any_process(self):
        runner = FakeRunner(stdout="{}")
        with self.assertRaises(LocalSpeechError) as err:
            LocalSpeech(platform_name="posix", runner=runner).listen()
        self.assertEqual(err.exception.code, "unsupported_platform")
        self.assertEqual(runner.calls, [])
        speech = LocalSpeech(platform_name="nt", runner=runner)
        bad = [{"seconds": 0}, {"seconds": 31}, {"seconds": "x"}, {"culture": "en US"}, {"culture": "<script>"},
               {"end_silence_ms": 50}, {"end_silence_ms": "x"}, {"min_confidence": 2}, {"commands": "open"},
               {"commands": ["x"] * 101}, {"commands": ["  "]}, {"commands": [None]}, {"commands": ["x" * 81]}]
        for kwargs in bad:
            with self.assertRaises(LocalSpeechError) as err:
                speech.listen(**kwargs)
            self.assertEqual(err.exception.code, "bad_request", kwargs)
        self.assertEqual(runner.calls, [])
        payload = build_payload(seconds=3, commands=[" go  home "])
        self.assertEqual(payload["commands"], ["go home"])
        self.assertEqual(payload["seconds"], 3.0)
        self.assertEqual(parse_speech_output('log\n{"ok": true, "heard": false}\n'), {"ok": True, "heard": False})


class LocalSpeechRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.old_xdg = os.environ.get("XDG_DATA_HOME")
        os.environ["XDG_DATA_HOME"] = str(Path(self.tmp.name) / "data")
        self.disp = Dispatcher(self.home)

    def tearDown(self):
        self.disp.shutdown({})
        if self.old_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self.old_xdg
        self.tmp.cleanup()

    def test_route_is_gated_by_k14(self):
        self.disp.dispatch("features.set", {"feature_id": "K14", "enabled": False})
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("voice.listen_local", {})
        self.assertEqual(getattr(err.exception, "code", ""), "feature_disabled")
        self.disp.dispatch("features.set", {"feature_id": "K14", "enabled": True})

    def test_route_uses_the_real_platform_and_reports_it_honestly(self):
        if os.name == "nt":
            self.skipTest("the Linux host check only")
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("voice.listen_local", {"seconds": 3})
        self.assertEqual(getattr(err.exception, "code", ""), "unsupported_platform")

    def test_route_returns_parsed_speech_from_the_injected_driver(self):
        class FakeSpeech:
            def __init__(self):
                self.kwargs = None

            def listen(self, **kwargs):
                self.kwargs = kwargs
                return {"ok": True, "engine": "windows-system-speech", "heard": True, "text": "open business",
                        "confidence": 0.88, "accepted": True, "culture": "en-US", "seconds": 5.0}

        fake = FakeSpeech()
        self.disp._local_speech = fake
        out = self.disp.dispatch("voice.listen_local", {"seconds": 5, "commands": ["open business"], "culture": "en-GB"})
        self.assertTrue(out["accepted"])
        self.assertEqual(out["method"], "voice.listen_local")
        self.assertEqual(fake.kwargs["seconds"], 5)
        self.assertEqual(fake.kwargs["commands"], ["open business"])
        self.assertEqual(fake.kwargs["culture"], "en-GB")
        self.assertEqual(fake.kwargs["end_silence_ms"], 430)
        self.assertEqual(fake.kwargs["min_confidence"], 0.65)

    def test_switches_k13_k14_are_on_by_default(self):
        features = FeatureStore(self.home).load()
        self.assertTrue(features["K13"])
        self.assertTrue(features["K14"])


if __name__ == "__main__":
    unittest.main()
