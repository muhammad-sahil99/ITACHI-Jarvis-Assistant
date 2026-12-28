"""Group C (agents) and D (models) checks: per-key limits, quota manager, difficulty routing, web research, voice failover."""
import json
import tempfile
import unittest
from pathlib import Path

from jarvis_ai.automation.service import ActionError, AutomationService
from jarvis_ai.bridge import BridgeError
from jarvis_ai.config import ConfigStore
from jarvis_ai.providers import HttpTransport, HttpResponse, ProviderError, ProviderService
from jarvis_ai.quota import QuotaTracker
from jarvis_ai.quota_manager import QuotaManager
from jarvis_ai.sidecar import Dispatcher
from jarvis_ai.voice import VoiceError, VoiceService


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeTransport(HttpTransport):
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, headers=None, json_body=None, timeout=60.0):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": json_body})
        return self.handler(method, url, dict(headers or {}), json_body)


def ok(payload, headers=None, status=200):
    return HttpResponse(status, headers or {}, payload, json.dumps(payload))


def chat_ok(content="hi", model=None, status=200):
    return ok({"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 4, "completion_tokens": 2}})


class ModelsD2D3D4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = ConfigStore(self.home)
        self.clock = Clock()
        self.tracker = QuotaTracker(self.home / "quota_state.json", clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def service(self, handler, features=None):
        transport = FakeTransport(handler)
        svc = ProviderService(self.store, transport=transport, tracker=self.tracker, clock=self.clock, features=features)
        return svc, transport

    # ---------- D2: per-key limits with RPM / RPD / TPM ----------
    def test_key_rpm_limit_moves_to_the_next_key_and_recovers_next_minute(self):
        svc, transport = self.service(lambda m, u, h, b: chat_ok("ok " + h.get("Authorization", "")))
        svc.configure("openai", {"models": ["gpt-4.1-mini"]})
        svc.add_key("openai", "sk-first-000001")
        cfg = svc.add_key("openai", "sk-second-00002")
        key1 = next(x for x in cfg["providers"] if x["id"] == "openai")["keys"][0]["id"]
        cfg = svc.set_key_limits("openai", key1, {"rpm": 1})
        p = next(x for x in cfg["providers"] if x["id"] == "openai")
        self.assertEqual(p["keys"][0]["limits"], {"rpm": 1})

        first = svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})
        self.assertIn("sk-first-000001", first["content"])
        self.assertEqual(len(first["attempts"]), 1)
        # Same minute: key 1 is at its RPM limit, so the call goes straight to key 2.
        second = svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})
        self.assertNotEqual(second["key_id"], first["key_id"])
        self.assertEqual(len(second["attempts"]), 1)
        self.assertEqual(len(transport.calls), 2)
        rows = {r["key_id"]: r for r in svc.quota() if r["provider_id"] == "openai"}
        self.assertEqual(rows[first["key_id"]]["limit_rpm"], 1.0)
        self.assertEqual(rows[first["key_id"]]["minute_requests"], 1)
        # Next minute: key 1 is usable again.
        self.clock.advance(61)
        third = svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})
        self.assertEqual(third["key_id"], first["key_id"])

    def test_key_rpd_and_tpm_limits(self):
        svc, transport = self.service(lambda m, u, h, b: chat_ok("ok"))
        svc.configure("openai", {"models": ["gpt-4.1-mini"]})
        svc.add_key("openai", "sk-daily-000001")
        cfg = svc.add_key("openai", "sk-daily-000002")
        keys = next(x for x in cfg["providers"] if x["id"] == "openai")["keys"]
        svc.set_key_limits("openai", keys[0]["id"], {"rpd": 1})
        first = svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})
        self.assertEqual(first["key_id"], keys[0]["id"])
        second = svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})
        self.assertEqual(second["key_id"], keys[1]["id"])
        # TPM: key 1 would be fine by day count on a new call, but key 2 has a tiny token-per-minute budget.
        svc.set_key_limits("openai", keys[0]["id"], {"tpm": 1})
        svc.set_key_limits("openai", keys[1]["id"], {"tpm": 5000})
        third = svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})
        self.assertEqual(third["key_id"], keys[1]["id"])
        rows = {r["key_id"]: r for r in svc.quota() if r["provider_id"] == "openai"}
        self.assertEqual(rows[keys[0]["id"]]["limit_tpm"], 1.0)
        self.assertEqual(rows[keys[1]["id"]]["limit_rpd"], None)
        # Next minute the per-minute token budget is fresh again, and the day counter is below a new RPD limit.
        self.clock.advance(61)
        svc.set_key_limits("openai", keys[0]["id"], {"rpd": 5, "tpm": 5000})
        provider = next(x for x in svc.config["providers"] if x["id"] == "openai")
        self.assertTrue(svc.tracker.is_available(provider, keys[0]["id"], "gpt-4.1-mini", est_tokens=10))
        svc.set_key_limits("openai", keys[0]["id"], {"rpd": 1, "tpm": 5000})
        self.assertFalse(svc.tracker.is_available(provider, keys[0]["id"], "gpt-4.1-mini", est_tokens=10))

    def test_key_limits_validation_and_persistence(self):
        svc, _ = self.service(lambda m, u, h, b: chat_ok())
        svc.configure("openai", {"models": ["gpt-4.1-mini"]})
        cfg = svc.add_key("openai", "sk-limit-000001")
        key_id = next(x for x in cfg["providers"] if x["id"] == "openai")["keys"][0]["id"]
        svc.set_key_limits("openai", key_id, {"rpm": 5, "tpm": 1000})
        # A fresh service reloads the same limits from providers.json.
        again = ProviderService(ConfigStore(self.home), tracker=self.tracker, clock=self.clock)
        p = next(x for x in again.config["providers"] if x["id"] == "openai")
        self.assertEqual(p["keys"][0]["limits"], {"rpm": 5, "tpm": 1000})
        self.assertEqual(again.list_redacted()["providers"][3]["keys"][0]["limits"], {"rpm": 5, "tpm": 1000})
        with self.assertRaises(ProviderError) as ctx:
            again.set_key_limits("openai", key_id, {"bogus": 1})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ProviderError) as ctx:
            again.set_key_limits("openai", key_id, {"rpm": "fast"})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ProviderError) as ctx:
            again.set_key_limits("openai", "missing", {"rpm": 1})
        self.assertEqual(ctx.exception.code, "unknown_key")
        again.set_key_limits("openai", key_id, {})
        self.assertNotIn("limits", again.config["providers"][3]["keys"][0])

    # ---------- D3: dedicated quota manager, backoff and voice failover ----------
    def test_manager_backoff_grows_on_repeated_server_errors_when_d3_is_on(self):
        state = {"fail": True}

        def handler(m, u, h, b):
            if state["fail"]:
                return ok({"error": {"message": "Server down"}}, {}, 500)
            return chat_ok("back")

        svc, transport = self.service(handler)
        self.assertIsInstance(svc.manager, QuotaManager)
        svc.configure("openai", {"models": ["gpt-4.1-mini"]})
        svc.add_key("openai", "sk-back-000001")
        svc.add_key("openai", "sk-back-000002")
        with self.assertRaises(ProviderError) as ctx:
            svc.chat({"messages": [{"role": "user", "content": "same words"}], "max_tokens": 20})
        self.assertEqual(ctx.exception.code, "server")
        # Both keys were tried with the same messages, in one call.
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(transport.calls[0]["body"]["messages"], transport.calls[1]["body"]["messages"])
        first_delay = {r["cooldown_until"] for r in svc.quota() if r["provider_id"] == "openai"}
        self.assertEqual({round(t - self.clock.now) for t in first_delay}, {10})

        self.clock.advance(11)
        with self.assertRaises(ProviderError):
            svc.chat({"messages": [{"role": "user", "content": "same words"}], "max_tokens": 20})
        deltas = {round(r["cooldown_until"] - self.clock.now) for r in svc.quota() if r["provider_id"] == "openai"}
        self.assertEqual(deltas, {20})
        state["fail"] = False
        self.clock.advance(21)
        self.assertEqual(svc.chat({"messages": [{"role": "user", "content": "hi"}], "max_tokens": 20})["content"], "back")

    def test_backoff_stays_at_base_when_d3_is_off(self):
        svc, _ = self.service(lambda m, u, h, b: ok({"error": {"message": "Server down"}}, {}, 500), features=lambda fid: fid != "D3")
        svc.configure("openai", {"models": ["gpt-4.1-mini"]})
        svc.add_key("openai", "sk-back-000001")
        with self.assertRaises(ProviderError):
            svc.chat({"messages": [{"role": "user", "content": "hi"}]})
        self.clock.advance(11)
        with self.assertRaises(ProviderError):
            svc.chat({"messages": [{"role": "user", "content": "hi"}]})
        deltas = {round(r["cooldown_until"] - self.clock.now) for r in svc.quota() if r["provider_id"] == "openai"}
        self.assertEqual(deltas, {10})

    def test_rate_limit_retry_after_is_kept_and_second_key_serves(self):
        calls = {"n": 0}

        def handler(m, u, h, b):
            calls["n"] += 1
            if calls["n"] == 1:
                return ok({"error": {"message": "slow down"}}, {"Retry-After": "45"}, 429)
            return chat_ok("served by key 2")

        svc, transport = self.service(handler)
        svc.configure("openai", {"models": ["gpt-4.1-mini"]})
        svc.add_key("openai", "sk-rl-000001")
        svc.add_key("openai", "sk-rl-000002")
        result = svc.chat({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(result["content"], "served by key 2")
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["attempts"][0]["error"], "rate_limit")
        cooled = [r for r in svc.quota() if r["provider_id"] == "openai" and r["cooldown_until"] > self.clock.now]
        self.assertEqual(len(cooled), 1)
        self.assertEqual(round(cooled[0]["cooldown_until"] - self.clock.now), 45)

    def test_voice_failover_uses_the_next_key_only_when_d3_is_on(self):
        def handler(m, u, h, b):
            if h.get("Authorization") == "Bearer sk-voice-000001":
                return HttpResponse(429, {}, None, "slow down")
            return HttpResponse(200, {}, None, "", b"ID3AUDIO")

        keys = lambda: ["sk-voice-000001", "sk-voice-000002"]
        service = VoiceService(lambda: None, self.home, transport=FakeTransport(handler), keys_getter=keys, features=lambda fid: True)
        out = service.speak("Hello there")
        self.assertTrue(out["failover"])
        self.assertEqual(out["key_index"], 1)
        self.assertEqual(Path(out["path"]).read_bytes(), b"ID3AUDIO")

        strict = VoiceService(lambda: None, self.home, transport=FakeTransport(handler), keys_getter=keys, features=lambda fid: fid != "D3")
        with self.assertRaises(VoiceError) as ctx:
            strict.speak("Hello there")
        self.assertEqual(ctx.exception.code, "voice_failed")

        none = VoiceService(lambda: None, self.home, transport=FakeTransport(handler), keys_getter=lambda: [])
        with self.assertRaises(VoiceError) as ctx:
            none.speak("Hello there")
        self.assertEqual(ctx.exception.code, "no_voice_provider")

    # ---------- D4: difficulty and per-role model routing ----------
    def test_difficulty_and_role_preferences_pick_the_model(self):
        svc, _ = self.service(lambda m, u, h, b: chat_ok(b["model"]))
        svc.configure("openai", {"models": ["gpt-4.1-mini", "gpt-4.1"]})
        svc.add_key("openai", "sk-route-000001")
        svc.set_routing({"model_preferences": {"easy": "gpt-4.1-mini", "hard": "gpt-4.1", "coder": "gpt-4.1"}})

        easy = svc.chat({"messages": [{"role": "user", "content": "say hello"}], "max_tokens": 20})
        self.assertEqual(easy["difficulty"], "easy")
        self.assertEqual(easy["model"], "gpt-4.1-mini")

        hard = svc.chat({"messages": [{"role": "user", "content": "Plan the architecture and debug this service step by step"}], "max_tokens": 20})
        self.assertEqual(hard["difficulty"], "hard")
        self.assertEqual(hard["model"], "gpt-4.1")

        # A long prompt is hard even without a keyword; the system guide is ignored for size.
        long_text = "context " * 400
        bigger = svc.chat({"messages": [{"role": "system", "content": "x" * 20000}, {"role": "user", "content": long_text}], "max_tokens": 20})
        self.assertEqual(bigger["difficulty"], "hard")

        # Explicit hint wins over the heuristic.
        forced = svc.chat({"messages": [{"role": "user", "content": "hi"}], "difficulty": "hard", "max_tokens": 20})
        self.assertEqual((forced["difficulty"], forced["model"]), ("hard", "gpt-4.1"))

        # Per-role purpose: the coder role preference beats the easy-class preference.
        coder = svc.chat({"messages": [{"role": "user", "content": "hi"}], "purpose": "coder", "max_tokens": 20})
        self.assertEqual(coder["model"], "gpt-4.1")
        self.assertEqual(coder["difficulty"], "easy")

        # Vision always routes as hard.
        vision = svc.chat({"messages": [{"role": "user", "content": "look"}], "needs": {"vision": True}, "max_tokens": 20})
        self.assertEqual(vision["difficulty"], "hard")

    def test_difficulty_routing_switches_off(self):
        svc, _ = self.service(lambda m, u, h, b: chat_ok(b["model"]), features=lambda fid: fid != "D4")
        svc.configure("openai", {"models": ["gpt-4.1-mini", "gpt-4.1"]})
        svc.add_key("openai", "sk-route-000001")
        svc.set_routing({"model_preferences": {"easy": "gpt-4.1-mini", "hard": "gpt-4.1"}})
        result = svc.chat({"messages": [{"role": "user", "content": "Plan and debug everything step by step"}], "max_tokens": 20})
        self.assertEqual(result["difficulty"], "")
        self.assertEqual(result["model"], "gpt-4.1-mini")

        on = self.service(lambda m, u, h, b: chat_ok(b["model"]))[0]
        on.set_routing({"difficulty": {"enabled": False}})
        off_result = on.chat({"messages": [{"role": "user", "content": "Plan and debug everything step by step"}], "max_tokens": 20})
        self.assertEqual(off_result["difficulty"], "")

    def test_set_routing_validates_input(self):
        svc, _ = self.service(lambda m, u, h, b: chat_ok())
        with self.assertRaises(ProviderError) as ctx:
            svc.set_routing({"bogus": 1})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ProviderError) as ctx:
            svc.set_routing({"model_preferences": "gpt-4.1"})
        self.assertEqual(ctx.exception.code, "bad_request")
        cfg = svc.set_routing({"allow_paid": False, "max_attempts": 99, "difficulty": {"easy_max_tokens": 5}})
        routing = cfg["routing"]
        self.assertFalse(routing["allow_paid"])
        self.assertEqual(routing["max_attempts"], 12)
        self.assertEqual(routing["difficulty"]["easy_max_tokens"], 20)
        self.assertTrue(routing["difficulty"]["enabled"])

    # ---------- sidecar routes for D2 and D4 ----------
    def test_sidecar_key_limit_and_routing_routes_and_switches(self):
        disp = Dispatcher(self.home, transport=FakeTransport(lambda m, u, h, b: chat_ok()))
        disp.providers.add_key("openai", "sk-side-000001")
        key_id = next(x for x in disp.providers.config["providers"] if x["id"] == "openai")["keys"][0]["id"]
        out = disp.dispatch("providers.set_key_limits", {"provider_id": "openai", "key_id": key_id, "limits": {"rpm": 7}})
        self.assertEqual(out["config"]["providers"][3]["keys"][0]["limits"], {"rpm": 7})
        with self.assertRaises(BridgeError) as ctx:
            disp.dispatch("providers.set_key_limits", {"provider_id": "openai", "key_id": key_id, "limits": {"rpm": -1}})
        self.assertEqual(ctx.exception.code, "bad_request")
        routing = disp.dispatch("providers.set_routing", {"routing": {"model_preferences": {"coder": "gpt-4.1"}}})
        self.assertEqual(routing["routing"]["model_preferences"], {"coder": "gpt-4.1"})

        from jarvis_ai.features import FeatureStore

        FeatureStore(self.home).set("D2", False)
        FeatureStore(self.home).set("D4", False)
        disp2 = Dispatcher(self.home, transport=FakeTransport(lambda m, u, h, b: chat_ok()))
        with self.assertRaises(BridgeError) as ctx:
            disp2.dispatch("providers.set_key_limits", {"provider_id": "openai", "key_id": key_id, "limits": {"rpm": 1}})
        self.assertEqual(ctx.exception.code, "feature_disabled")
        with self.assertRaises(BridgeError) as ctx:
            disp2.dispatch("providers.set_routing", {"routing": {"max_attempts": 2}})
        self.assertEqual(ctx.exception.code, "feature_disabled")


class WebC6Tests(unittest.TestCase):
    PAGE = (
        "<html><head><title>Example Page</title><style>.x{color:red}</style></head>"
        "<body><h1>Hello</h1><p>Useful text here.</p><script>bad()</script>"
        "<a href='https://a.test/x'>Link</a></body></html>"
    )
    SEARCH = (
        "<html><body>"
        "<div class='result'><a class='result__a' href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fpage&amp;rut=1'>Example Page</a>"
        "<a class='result__snippet' href='#'>Useful <b>text</b> here.</a></div>"
        "<div class='result'><a class='result__a' href='https://direct.test/second'>Second Result</a>"
        "<div class='result__snippet'>More info about it</div></div>"
        "</body></html>"
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def web_transport(self):
        def handler(method, url, headers, body):
            if "duckduckgo.com" in url:
                return HttpResponse(200, {}, None, self.SEARCH)
            if url == "https://example.org/page":
                return HttpResponse(200, {}, None, self.PAGE)
            if url == "https://example.org/down":
                return HttpResponse(503, {}, None, "down")
            return HttpResponse(404, {}, None, "missing")
        return FakeTransport(handler)

    def service(self, features=None):
        return AutomationService(self.home, features=features or (lambda fid: True), web_transport=self.web_transport())

    def test_web_fetch_reads_page_text_and_verify_reads_it_again(self):
        svc = self.service()
        result = svc.execute("web.fetch", {"url": "https://example.org/page"})
        self.assertEqual(result["title"], "Example Page")
        self.assertIn("Hello", result["text"])
        self.assertIn("Useful text here.", result["text"])
        self.assertNotIn("bad()", result["text"])
        self.assertNotIn("color:red", result["text"])
        self.assertEqual(result["links"][0]["href"], "https://a.test/x")
        ok = svc.verify("web", {"method": "web.fetch", "call_args": {"url": "https://example.org/page"}, "evidence": result, "expect": {"title_contains": "Example", "text_contains": ["Useful text"]}})
        self.assertTrue(ok["verified"])
        self.assertEqual(ok["method"], "web.observe")
        bad = svc.verify("web", {"method": "web.fetch", "call_args": {"url": "https://example.org/page"}, "evidence": result, "expect": {"text_contains": ["Not on the page"]}})
        self.assertFalse(bad["verified"])
        # No expect: a page with text verifies itself.
        plain = svc.verify("web", {"method": "web.fetch", "call_args": {"url": "https://example.org/page"}, "evidence": result})
        self.assertTrue(plain["verified"])

    def test_web_search_parses_results_and_verify_checks_them(self):
        svc = self.service()
        result = svc.execute("web.search", {"query": "example useful", "max_results": 5})
        self.assertEqual(result["count"], 2)
        first, second = result["results"]
        self.assertEqual(first["title"], "Example Page")
        self.assertEqual(first["url"], "https://example.org/page")
        self.assertEqual(first["snippet"], "Useful text here.")
        self.assertEqual(second["url"], "https://direct.test/second")
        self.assertEqual(second["snippet"], "More info about it")
        ok = svc.verify("web", {"method": "web.search", "evidence": result, "expect": {"text_contains": ["second result"]}})
        self.assertTrue(ok["verified"])
        bad = svc.verify("web", {"method": "web.search", "evidence": result, "expect": {"text_contains": ["unrelated"]}})
        self.assertFalse(bad["verified"])

    def test_web_refuses_private_hosts_and_reports_http_errors(self):
        svc = self.service()
        for url in ("http://127.0.0.1/admin", "http://localhost:8080/x", "http://10.0.0.5/", "http://192.168.1.2/", "http://[::1]/", "http://evil.local/"):
            with self.assertRaises(ActionError) as ctx:
                svc.execute("web.fetch", {"url": url})
            self.assertEqual(ctx.exception.code, "blocked_host", url)
        for url in ("file:///C:/Windows/win.ini", "ftp://example.org/x", "not a url", ""):
            with self.assertRaises(ActionError) as ctx:
                svc.execute("web.fetch", {"url": url})
            self.assertEqual(ctx.exception.code, "bad_request", url)
        with self.assertRaises(ActionError) as ctx:
            svc.execute("web.fetch", {"url": "https://example.org/down"})
        self.assertEqual(ctx.exception.code, "http_error")
        with self.assertRaises(ActionError) as ctx:
            svc.execute("web.search", {"query": ""})
        self.assertEqual(ctx.exception.code, "bad_request")
        with self.assertRaises(ActionError) as ctx:
            svc.execute("web.nope", {})
        self.assertEqual(ctx.exception.code, "unknown_action")

    def test_web_actions_follow_the_c6_switch(self):
        off = self.service(features=lambda fid: fid != "C6")
        with self.assertRaises(ActionError) as ctx:
            off.execute("web.fetch", {"url": "https://example.org/page"})
        self.assertEqual(ctx.exception.code, "feature_disabled")
        with self.assertRaises(ActionError) as ctx:
            off.verify("web", {"method": "web.fetch", "call_args": {"url": "https://example.org/page"}})
        self.assertEqual(ctx.exception.code, "feature_disabled")

    def test_sidecar_exposes_web_tools_and_accepts_web_steps_in_skills(self):
        def handler(method, url, headers, body):
            if "duckduckgo.com" in url:
                return HttpResponse(200, {}, None, WebC6Tests.SEARCH)
            return HttpResponse(200, {}, None, WebC6Tests.PAGE)

        disp = Dispatcher(self.home, transport=FakeTransport(handler))
        tools = disp.dispatch("tools.list", {})
        self.assertEqual(tools["web"], ["web.search", "web.fetch"])
        fetched = disp.dispatch("web.fetch", {"url": "https://example.org/page"})
        self.assertEqual(fetched["title"], "Example Page")
        found = disp.dispatch("web.search", {"query": "example useful"})
        self.assertEqual(found["results"][0]["url"], "https://example.org/page")
        saved = disp.dispatch("skills.record", {
            "name": "Read the example page",
            "steps": [{"method": "web.fetch", "target": "Example Page", "args": {"url": "https://example.org/page"}, "expect": {"text_contains": ["Useful text"]}, "risk": "read"}],
        })
        self.assertTrue(saved["ok"])

        from jarvis_ai.features import FeatureStore

        FeatureStore(self.home).set("C6", False)
        disp2 = Dispatcher(self.home, transport=FakeTransport(handler))
        self.assertEqual(disp2.dispatch("tools.list", {})["web"], [])
        with self.assertRaises(BridgeError) as ctx:
            disp2.dispatch("web.fetch", {"url": "https://example.org/page"})
        self.assertEqual(ctx.exception.code, "feature_disabled")
        with self.assertRaises(BridgeError):
            disp2.dispatch("skills.record", {
                "name": "Read the example page again",
                "steps": [{"method": "web.fetch", "target": "Example Page", "args": {"url": "https://example.org/page"}, "expect": {}, "risk": "read"}],
            })


if __name__ == "__main__":
    unittest.main()
