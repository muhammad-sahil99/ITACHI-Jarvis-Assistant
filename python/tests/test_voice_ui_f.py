"""Group F (voice and interface) checks: F1 speech-to-text and preferences, F2 sound files,
F3 holo panels, F4 Control Center views and sandbox report, and the feature switches."""
import json
import os
import stat
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from jarvis_ai import audio_fx, control, holo
from jarvis_ai.bridge import BridgeError
from jarvis_ai.features import FeatureStore
from jarvis_ai.providers import HttpTransport, HttpResponse, RawBody
from jarvis_ai.sidecar import Dispatcher
from jarvis_ai.voice import TRANSCRIBE_URL, VoiceError, VoiceService


class FakeTransport(HttpTransport):
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, headers=None, json_body=None, timeout=60.0):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": json_body, "timeout": timeout})
        return self.handler(method, url, dict(headers or {}), json_body)


def ok(payload, status=200):
    return HttpResponse(status, {}, payload, json.dumps(payload))


class VoiceF1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.wav = self.home / "record.wav"
        self.wav.write_bytes(audio_fx.render_wav("listen"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_transcribe_sends_one_multipart_form_to_openai_and_returns_text(self):
        transport = FakeTransport(lambda m, u, h, b: ok({"text": " open the panel "}))
        svc = VoiceService(lambda: "sk-voice-000001", self.home, transport=transport, features=lambda fid: True)
        out = svc.transcribe(self.wav, language="en", prompt="JARVIS")
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "open the panel")
        self.assertFalse(out["failover"])
        self.assertEqual(out["key_index"], 0)
        self.assertEqual(out["source_bytes"], self.wav.stat().st_size)
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], TRANSCRIBE_URL)
        self.assertEqual(call["headers"]["Authorization"], "Bearer sk-voice-000001")
        body = call["body"]
        self.assertIsInstance(body, RawBody)
        self.assertTrue(body.content_type.startswith("multipart/form-data; boundary="))
        boundary = body.content_type.split("boundary=")[1].encode()
        self.assertIn(b'name="model"\r\n\r\ngpt-4o-mini-transcribe', body.data)
        self.assertIn(b'name="response_format"\r\n\r\njson', body.data)
        self.assertIn(b'name="language"\r\n\r\nen', body.data)
        self.assertIn(b'name="prompt"\r\n\r\nJARVIS', body.data)
        self.assertIn(b'name="file"; filename="audio.wav"', body.data)
        self.assertIn(b"Content-Type: audio/wav", body.data)
        self.assertIn(self.wav.read_bytes(), body.data)
        self.assertTrue(body.data.endswith(b"--" + boundary + b"--\r\n"))
        self.assertNotIn(b"sk-voice-000001", body.data)

    def test_transcribe_failover_follows_the_d3_switch(self):
        def handler(m, u, h, b):
            if h.get("Authorization") == "Bearer sk-voice-000001":
                return HttpResponse(429, {}, None, "slow down")
            return ok({"text": "second key"})

        keys = lambda: ["sk-voice-000001", "sk-voice-000002"]
        svc = VoiceService(lambda: None, self.home, transport=FakeTransport(handler), keys_getter=keys, features=lambda fid: True)
        out = svc.transcribe(self.wav)
        self.assertEqual(out["text"], "second key")
        self.assertTrue(out["failover"])
        self.assertEqual(out["key_index"], 1)

        strict = VoiceService(lambda: None, self.home, transport=FakeTransport(handler), keys_getter=keys, features=lambda fid: fid != "D3")
        with self.assertRaises(VoiceError) as ctx:
            strict.transcribe(self.wav)
        self.assertEqual(ctx.exception.code, "voice_failed")

    def test_transcribe_checks_file_key_and_provider_errors(self):
        transport = FakeTransport(lambda m, u, h, b: ok({"text": ""}))
        svc = VoiceService(lambda: "sk-voice-000001", self.home, transport=transport)
        with self.assertRaises(VoiceError) as ctx:
            svc.transcribe("")
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(VoiceError) as ctx:
            svc.transcribe(self.home / "missing.wav")
        self.assertEqual(ctx.exception.code, "not_found")
        bad = self.home / "notes.txt"
        bad.write_text("hello", encoding="utf-8")
        with self.assertRaises(VoiceError) as ctx:
            svc.transcribe(bad)
        self.assertEqual(ctx.exception.code, "bad_request")
        empty = self.home / "empty.wav"
        empty.write_bytes(b"")
        with self.assertRaises(VoiceError) as ctx:
            svc.transcribe(empty)
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(VoiceError) as ctx:
            svc.transcribe(self.wav)
        self.assertEqual(ctx.exception.code, "voice_failed")  # no text in the reply
        none = VoiceService(lambda: None, self.home, transport=transport)
        with self.assertRaises(VoiceError) as ctx:
            none.transcribe(self.wav)
        self.assertEqual(ctx.exception.code, "no_voice_provider")
        self.assertEqual(len(transport.calls), 1)  # no network call without a key or with a bad file

    def test_preferences_default_voice_on_and_persist_with_0600(self):
        svc = VoiceService(lambda: "sk-voice-000001", self.home, transport=FakeTransport(lambda *a: ok({})))
        status = svc.status()
        self.assertTrue(status["auto_speak"])  # voice-by-default when F1 is on
        self.assertTrue(status["stt_available"])
        self.assertEqual(status["stt_model"], "gpt-4o-mini-transcribe")
        prefs = svc.set_preferences({"auto_speak": False, "voice": "coral", "stt_model": "gpt-4o-transcribe"})
        self.assertEqual(prefs, {"auto_speak": False, "voice": "coral", "stt_model": "gpt-4o-transcribe"})
        self.assertEqual(svc.voice, "coral")
        self.assertEqual(svc.stt_model, "gpt-4o-transcribe")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(svc.prefs_path.stat().st_mode), 0o600)
        again = VoiceService(lambda: None, self.home, transport=FakeTransport(lambda *a: ok({})))
        self.assertEqual(again.preferences()["voice"], "coral")
        self.assertFalse(again.preferences()["auto_speak"])
        self.assertEqual(again.stt_model, "gpt-4o-transcribe")
        # The chosen voice is sent to the speech endpoint.
        transport = FakeTransport(lambda m, u, h, b: HttpResponse(200, {}, None, "", b"MP3"))
        speaker = VoiceService(lambda: "sk-voice-000001", self.home, transport=transport)
        speaker.speak("hello")
        self.assertEqual(transport.calls[0]["body"]["voice"], "coral")
        for bad in ({"auto_speak": "yes"}, {"voice": "../x"}, {"stt_model": "two words"}, {"bogus": 1}, "no"):
            with self.assertRaises(VoiceError) as ctx:
                svc.set_preferences(bad)
            self.assertEqual(ctx.exception.code, "bad_request")

    def test_sidecar_voice_routes_and_f1_switch(self):
        def handler(m, u, h, b):
            if u == TRANSCRIBE_URL:
                return ok({"text": "hello jarvis"})
            return HttpResponse(200, {}, None, "", b"MP3DATA")

        disp = Dispatcher(self.home, transport=FakeTransport(handler))
        disp.providers.add_key("openai", "sk-side-000001")
        out = disp.dispatch("voice.transcribe", {"path": str(self.wav)})
        self.assertEqual(out["text"], "hello jarvis")
        prefs = disp.dispatch("voice.preferences", {"patch": {"auto_speak": False}})
        self.assertFalse(prefs["preferences"]["auto_speak"])
        got = disp.dispatch("voice.preferences", {})
        self.assertFalse(got["preferences"]["auto_speak"])
        spoken = disp.dispatch("voice.speak", {"text": "hello"})
        self.assertTrue(spoken["ok"])
        self.assertEqual(Path(spoken["path"]).read_bytes(), b"MP3DATA")
        self.assertTrue(disp.dispatch("voice.status", {})["stt_available"])

        FeatureStore(self.home).set("F1", False)
        disp2 = Dispatcher(self.home, transport=FakeTransport(handler))
        for method, params in (("voice.transcribe", {"path": str(self.wav)}), ("voice.preferences", {})):
            with self.assertRaises(BridgeError) as ctx:
                disp2.dispatch(method, params)
            self.assertEqual(ctx.exception.code, "feature_disabled")
        self.assertFalse(disp2.dispatch("voice.status", {})["available"])


class SoundF2Tests(unittest.TestCase):
    def test_sound_files_are_valid_wav_and_written_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sounds = audio_fx.ensure_sounds(home)
            self.assertEqual([s["name"] for s in sounds], ["listen", "done", "alert", "error"])
            for item in sounds:
                path = Path(item["path"])
                self.assertTrue(path.is_file())
                self.assertEqual(item["bytes"], path.stat().st_size)
                with wave.open(str(path), "rb") as handle:
                    self.assertEqual(handle.getnchannels(), 1)
                    self.assertEqual(handle.getsampwidth(), 2)
                    self.assertEqual(handle.getframerate(), audio_fx.SAMPLE_RATE)
                    frames = handle.readframes(handle.getnframes())
                self.assertGreater(len(frames), 400)
                values = struct.unpack("<" + "h" * (len(frames) // 2), frames)
                self.assertGreater(max(abs(v) for v in values), 1000)  # not silence
                self.assertLessEqual(max(abs(v) for v in values), 32767)
            first = Path(sounds[0]["path"])
            first.write_bytes(b"keep")
            again = audio_fx.ensure_sounds(home)
            self.assertEqual(Path(again[0]["path"]).read_bytes(), b"keep")  # existing file is not replaced
            with self.assertRaises(ValueError):
                audio_fx.render_wav("bogus")
            disp = Dispatcher(home)
            out = disp.dispatch("sound.list", {})
            self.assertEqual(out["count"], 4)
            FeatureStore(home).set("F2", False)
            with self.assertRaises(BridgeError) as ctx:
                Dispatcher(home).dispatch("sound.list", {})
            self.assertEqual(ctx.exception.code, "feature_disabled")


class HoloF3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_validates_and_keeps_recent_panels(self):
        store = holo.HoloStore(limit=2)
        panel = store.show({"title": "How the solar system works", "summary": "  Short   summary ", "points": [{"label": "Sun", "text": "At the center"}, "Orbits"], "kind": "explain"})
        self.assertTrue(panel["id"].startswith("holo-"))
        self.assertEqual(panel["title"], "How the solar system works")
        self.assertEqual(panel["summary"], "Short summary")
        self.assertEqual(panel["points"], [{"label": "Sun", "text": "At the center"}, {"label": "", "text": "Orbits"}])
        self.assertEqual(panel["source"], "JARVIS")
        store.show({"title": "Two", "points": ["a"]})
        store.show({"title": "Three", "summary": "s"})
        self.assertEqual([p["title"] for p in store.list()], ["Two", "Three"])
        bad_cases = [
            "not a dict", {}, {"title": ""}, {"title": "x"}, {"title": "x", "summary": "s", "kind": "bogus"},
            {"title": "x", "summary": "s", "points": ["a"] * 13}, {"title": "x", "summary": "s", "points": "no"},
            {"title": "x", "summary": "s", "extra": 1}, {"title": "x", "summary": "s", "points": [{"label": "a", "text": "b", "bad": 1}]},
            {"title": "", "summary": "s"},
        ]
        for payload in bad_cases:
            with self.assertRaises(holo.HoloError):
                holo.normalize_panel(payload)
        self.assertLessEqual(len(holo.normalize_panel({"title": "x" * 500, "summary": "ok"})["title"]), 100)

    def test_sidecar_holo_routes_emit_event_and_follow_the_f3_switch(self):
        events = []
        disp = Dispatcher(self.home, emit=lambda name, data: events.append((name, data)))
        out = disp.dispatch("holo.show", {"title": "Plan", "summary": "Three steps", "points": ["One", "Two"], "kind": "plan"})
        panel = out["panel"]
        self.assertEqual(panel["kind"], "plan")
        self.assertEqual(events[-1][0], "holo.show")
        self.assertEqual(events[-1][1]["id"], panel["id"])
        listed = disp.dispatch("holo.list", {})
        self.assertEqual(listed["panels"][0]["title"], "Plan")
        with self.assertRaises(BridgeError) as ctx:
            disp.dispatch("holo.show", {"title": ""})
        self.assertEqual(ctx.exception.code, "bad_request")

        FeatureStore(self.home).set("F3", False)
        off = Dispatcher(self.home)
        for method in ("holo.show", "holo.list"):
            with self.assertRaises(BridgeError) as ctx:
                off.dispatch(method, {"title": "T", "summary": "S"})
            self.assertEqual(ctx.exception.code, "feature_disabled")

    def test_tools_list_exposes_ui_tools_with_their_switches(self):
        disp = Dispatcher(self.home)
        self.assertEqual(disp.dispatch("tools.list", {})["ui"], ["ui.open", "holo.show"])
        FeatureStore(self.home).set("F3", False)
        self.assertEqual(Dispatcher(self.home).dispatch("tools.list", {})["ui"], ["ui.open"])
        FeatureStore(self.home).set("F4", False)
        self.assertEqual(Dispatcher(self.home).dispatch("tools.list", {})["ui"], [])


class ControlF4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_view_names_are_normalised_and_unknown_views_are_rejected(self):
        self.assertEqual(control.normalize_view("Chat"), "chat")
        self.assertEqual(control.normalize_view("control center"), "permissions")
        self.assertEqual(control.normalize_view("Providers"), "models")
        self.assertEqual(control.normalize_view("Business"), "business")
        self.assertEqual(len(control.view_list()), len(control.VIEWS))
        self.assertIn("sandbox", [v["id"] for v in control.view_list()])
        for bad in ("", None, "nope", "settings"):
            with self.assertRaises(control.ControlError):
                control.normalize_view(bad)

    def test_sandbox_report_is_honest_about_missing_items(self):
        status = control.sandbox_status({})
        self.assertFalse(status["managed"])
        self.assertFalse(status["worker_session"])
        self.assertIn("Docker", " ".join(status["warnings"]))
        self.assertIn("WSL", " ".join(status["warnings"]))
        self.assertFalse(status["docker"]["desktop"])
        self.assertFalse(status["isolated_browser_profile"])
        self.assertTrue(status["note"])
        with tempfile.TemporaryDirectory() as chromed:
            report = control.sandbox_status({"PLAYWRIGHT_BROWSERS_PATH": chromed})
            self.assertTrue(report["isolated_browser_profile"])
            self.assertNotIn("Chromium", " ".join(report["warnings"]))

    def test_sidecar_ui_open_emits_view_event_and_follows_the_f4_switch(self):
        events = []
        disp = Dispatcher(self.home, emit=lambda name, data: events.append((name, data)))
        views = disp.dispatch("ui.views", {})
        self.assertEqual(len(views["views"]), len(control.VIEWS))
        out = disp.dispatch("ui.open", {"view": "Usage"})
        self.assertEqual(out["view"], "usage")
        self.assertEqual(out["title"], "Usage")
        self.assertEqual(events[-1], ("ui.open", {"view": "usage", "title": "Usage"}))
        with self.assertRaises(BridgeError) as ctx:
            disp.dispatch("ui.open", {"view": "nope"})
        self.assertEqual(ctx.exception.code, "bad_request")
        self.assertTrue(disp.dispatch("sandbox.status", {})["note"])

        FeatureStore(self.home).set("F4", False)
        off = Dispatcher(self.home)
        for method, params in (("ui.open", {"view": "chat"}), ("ui.views", {}), ("sandbox.status", {})):
            with self.assertRaises(BridgeError) as ctx:
                off.dispatch(method, params)
            self.assertEqual(ctx.exception.code, "feature_disabled")


if __name__ == "__main__":
    unittest.main()
