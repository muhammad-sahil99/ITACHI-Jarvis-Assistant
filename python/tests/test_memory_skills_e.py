"""Group E checks that run on Linux: E1/E2 skills and capture, E4 fixes, E5 plugins, E6 MCP and local API."""
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis_ai import fixes_store, mcp, plugin_sdk, plugins, skills_store
from jarvis_ai.config import ConfigStore, default_config
from jarvis_ai.local_api import LocalApiError, LocalApiServer
from jarvis_ai.mcp import McpError, McpManager, McpStdioClient
from jarvis_ai.plugins import PluginActionError
from jarvis_ai.providers import HttpResponse
from jarvis_ai.sidecar import Dispatcher
from jarvis_ai.skills_store import SkillError

REPO = Path(__file__).resolve().parents[2]

FAKE_MCP = r'''
import json, os, sys, time
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    method = msg.get("method")
    rid = msg.get("id")
    if rid is None:
        continue
    if method == "initialize":
        reply = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}
    elif method == "tools/list":
        reply = {"tools": [
            {"name": "echo", "description": "Echo text", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
            {"name": "boom", "description": "Always fails", "inputSchema": {"type": "object"}},
            {"name": "sleep", "description": "Slow", "inputSchema": {"type": "object"}},
        ]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            reply = {"content": [{"type": "text", "text": json.dumps({"env": os.environ.get("FAKE_MODE"), "args": args})}], "isError": False}
        elif name == "boom":
            reply = {"content": [{"type": "text", "text": "it broke"}], "isError": True}
        elif name == "sleep":
            time.sleep(3)
            reply = {"content": [{"type": "text", "text": "late"}], "isError": False}
        else:
            reply = {"content": [], "isError": True}
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no such method"}}) + "\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": reply}) + "\n")
    sys.stdout.flush()
'''


class FakeTransport:
    def __init__(self, payload=None):
        self.requests = []
        self.payload = payload or {"choices": [{"message": {"content": "Hello from the fake model."}}], "usage": {"prompt_tokens": 3, "completion_tokens": 4}}

    def request(self, method, url, headers=None, json_body=None, timeout=60.0):
        self.requests.append({"method": method, "url": url, "headers": headers or {}, "body": json_body})
        return HttpResponse(200, {}, self.payload, "")


def error_code(exc):
    return getattr(exc, "code", "")


class SkillStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_get_validate_overwrite_delete(self):
        steps = [
            {"method": "browser.open_tab", "target": "example.com", "args": {"url": "https://example.com"}},
            {"method": "browser.type", "target": "Message", "args": {"tab_id": "$tab", "name": "Message", "text": "hello"}, "expect": {"text_contains": ["hello"]}},
        ]
        item = skills_store.record_skill(self.home, "Send note", steps, site="example.com", goal="send a note")
        self.assertEqual(item["id"], "send-note")
        self.assertEqual(item["source"], "manual")
        self.assertEqual(len(item["steps"]), 2)
        self.assertEqual(item["steps"][0]["risk"], "")  # classified when it runs
        self.assertEqual(skills_store.get_skill(self.home, "send note")["id"], "send-note")
        self.assertEqual(skills_store.get_skill(self.home, "send-note")["name"], "Send note")

        with self.assertRaises(SkillError) as dup:
            skills_store.record_skill(self.home, "Send note", steps[:1])
        self.assertEqual(error_code(dup.exception), "exists")
        replaced = skills_store.record_skill(self.home, "Send note", steps[:1], overwrite=True)
        self.assertEqual(replaced["id"], "send-note")
        self.assertEqual(replaced["created_at"], item["created_at"])
        self.assertEqual(len(skills_store.load_skills(self.home)[0]["steps"]), 1)

        removed = skills_store.delete_skill(self.home, "Send note")
        self.assertEqual(removed["name"], "Send note")
        self.assertIsNone(skills_store.delete_skill(self.home, "Send note"))
        self.assertEqual(skills_store.load_skills(self.home), [])

    def test_bad_skills_are_rejected(self):
        bad_cases = [
            ({"name": "", "steps": [{"method": "browser.open_tab"}]}, "bad_request"),
            ({"name": "x", "steps": []}, "bad_request"),
            ({"name": "x", "steps": [{"method": "skill.run", "args": {"name": "y"}}]}, "bad_request"),
            ({"name": "x", "steps": [{"method": "browser.nope"}]}, "unknown_method"),
            ({"name": "x", "steps": [{"method": "browser.open_tab", "args": "text"}]}, "bad_request"),
            ({"name": "x", "steps": [{"method": "browser.open_tab"}] * 41}, "too_large"),
        ]
        for payload, code in bad_cases:
            with self.assertRaises(SkillError) as err:
                skills_store.record_skill(self.home, payload["name"], payload["steps"], validate_method=lambda m: m in {"browser.open_tab", "browser.type"})
            self.assertEqual(error_code(err.exception), code, payload)
        # An unknown risk label falls back to write; an empty one means classify at run time.
        fallback = skills_store.record_skill(self.home, "x", [{"method": "browser.open_tab", "risk": "whatever"}, {"method": "browser.type", "risk": ""}], validate_method=lambda m: True)
        self.assertEqual([s["risk"] for s in fallback["steps"]], ["write", ""])
        skills_store.delete_skill(self.home, "x")
        self.assertEqual(skills_store.load_skills(self.home), [])


class SidecarSkillsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.disp = Dispatcher(self.home, transport=FakeTransport())

    def tearDown(self):
        self.disp.shutdown({})
        self.tmp.cleanup()

    def test_skill_routes_and_gating(self):
        self.assertEqual(self.disp.dispatch("skills.list", {})["skills"], [])
        recorded = self.disp.dispatch("skills.record", {
            "name": "Send note",
            "site": "example.com",
            "goal": "send a note",
            "steps": [
                {"method": "browser.open_tab", "target": "example.com", "args": {"url": "https://example.com"}},
                {"method": "browser.type", "target": "Message", "args": {"tab_id": "$tab", "name": "Message", "text": "hello"}},
            ],
        })
        skill = recorded["skill"]
        self.assertEqual(skill["name"], "Send note")
        self.assertEqual(skill["source"], "manual")
        listed = self.disp.dispatch("skills.list", {})
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["skills"][0]["steps"], 2)  # step count in the summary
        got = self.disp.dispatch("skills.get", {"name": "send-note"})
        self.assertEqual(len(got["skill"]["steps"]), 2)
        # B6 target_plan lookup reads the same file.
        hint = self.disp._skill_lookup("example.com", "send note")
        self.assertEqual(hint["skill_id"], "send-note")
        self.assertEqual(hint["steps"], 2)

        with self.assertRaises(Exception) as unknown:
            self.disp.dispatch("skills.record", {"name": "Bad", "steps": [{"method": "browser.nope"}]})
        self.assertEqual(error_code(unknown.exception), "unknown_method")
        with self.assertRaises(Exception) as nested:
            self.disp.dispatch("skills.record", {"name": "Bad", "steps": [{"method": "skill.run"}]})
        self.assertEqual(error_code(nested.exception), "bad_request")
        with self.assertRaises(Exception) as missing:
            self.disp.dispatch("skills.get", {"name": "absent"})
        self.assertEqual(error_code(missing.exception), "not_found")

        self.assertEqual(self.disp.dispatch("tools.list", {})["skills"], ["skill.run", "skill.record", "skill.list"])
        self.disp.dispatch("features.set", {"feature_id": "E2", "enabled": False})
        self.assertEqual(self.disp.dispatch("tools.list", {})["skills"], [])
        for method, params in (("skills.list", {}), ("skills.record", {"name": "X", "steps": [{"method": "browser.open_tab"}]}), ("skills.capture_start", {"name": "X"})):
            with self.assertRaises(Exception) as off:
                self.disp.dispatch(method, params)
            self.assertEqual(error_code(off.exception), "feature_disabled", method)

        self.disp.dispatch("features.set", {"feature_id": "E2", "enabled": True})
        deleted = self.disp.dispatch("skills.delete", {"name": "Send note"})
        self.assertEqual(deleted["deleted"]["name"], "Send note")
        with self.assertRaises(Exception) as gone:
            self.disp.dispatch("skills.delete", {"name": "Send note"})
        self.assertEqual(error_code(gone.exception), "not_found")

    def test_capture_records_only_state_changing_steps(self):
        started = self.disp.dispatch("skills.capture_start", {"name": "Write note", "site": "example.com"})
        self.assertTrue(started["active"])
        with self.assertRaises(Exception) as twice:
            self.disp.dispatch("skills.capture_start", {"name": "Other"})
        self.assertEqual(error_code(twice.exception), "bad_request")

        work = self.home / "work"
        work.mkdir()
        target = work / "note.txt"
        # A real file action runs through AutomationService, whose hook feeds the capture.
        self.disp.automation.execute("file.write", {"path": str(target), "content": "hello"})
        self.disp.automation.execute("file.read", {"path": str(target)})  # read-only: skipped
        self.disp._on_automation_action("browser.open_tab", {"url": "https://example.com", "worker": "Pilot", "headless": True}, {"ok": True, "tab_id": "tab-1"})
        self.disp._on_automation_action("browser.type", {"tab_id": "tab-1", "name": "Message", "text": "hi", "worker": "Pilot"}, {"ok": True})
        self.disp._on_automation_action("browser.read", {"tab_id": "tab-1"}, {"ok": True})
        self.disp._on_automation_action("desktop.observe", {}, {"ok": True})
        self.disp._on_automation_action("browser.click", {"tab_id": "tab-1", "name": "Send"}, {"ok": False})
        self.disp._on_automation_action("terminal.read", {"session": "default"}, {"ok": True})
        status = self.disp.dispatch("skills.capture_status", {})
        self.assertTrue(status["active"])
        self.assertEqual(status["steps"], 3)

        stopped = self.disp.dispatch("skills.capture_stop", {})
        self.assertEqual(stopped["steps"], 3)
        skill = stopped["skill"]
        self.assertEqual(skill["source"], "capture")
        self.assertEqual(skill["site"], "example.com")
        self.assertEqual([s["method"] for s in skill["steps"]], ["file.write", "browser.open_tab", "browser.type"])
        self.assertEqual(skill["steps"][0]["args"]["path"], str(target))
        self.assertEqual(skill["steps"][1]["args"], {"url": "https://example.com"})  # no worker/headless
        self.assertEqual(skill["steps"][2]["args"], {"tab_id": "$tab", "name": "Message", "text": "hi"})
        self.assertFalse(self.disp.dispatch("skills.capture_status", {})["active"])
        with self.assertRaises(Exception) as none:
            self.disp.dispatch("skills.capture_stop", {})
        self.assertEqual(error_code(none.exception), "bad_request")

        # Starting again with the same name replaces the captured skill.
        self.disp.dispatch("skills.capture_start", {"name": "Empty"})
        with self.assertRaises(Exception) as empty:
            self.disp.dispatch("skills.capture_stop", {})
        self.assertEqual(error_code(empty.exception), "bad_request")
        self.assertFalse(self.disp.dispatch("skills.capture_status", {})["active"])

        self.disp.dispatch("features.set", {"feature_id": "E3", "enabled": False})
        with self.assertRaises(Exception) as off:
            self.disp.dispatch("skills.capture_start", {"name": "X"})
        self.assertEqual(error_code(off.exception), "feature_disabled")


class FixStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_find_merge_delete_and_validation(self):
        item = fixes_store.record_fix(
            self.home, "browser.click", "Send button", ["browser.click", "desktop.click"], "browser.dom_click",
            notes="The key sk-abcdefghijklmnopqrstuvwx1234 was in a note", details="DOM click worked",
        )
        self.assertEqual(item["fix_method"], "browser.dom_click")
        self.assertEqual(item["success_count"], 1)
        self.assertNotIn("sk-abc", item["notes"])
        again = fixes_store.record_fix(self.home, "browser.click", "send button", ["browser.click", "browser.select"], "browser.dom_click")
        self.assertEqual(again["id"], item["id"])
        self.assertEqual(again["success_count"], 2)
        self.assertEqual(again["failed_methods"], ["browser.click", "desktop.click", "browser.select"])

        found = fixes_store.find_fixes(self.home, "browser.click", "the Send button on the page")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["id"], item["id"])
        self.assertEqual(fixes_store.find_fixes(self.home, "browser.click", "other"), [])
        self.assertEqual(fixes_store.find_fixes(self.home, "file.write", "Send button"), [])
        self.assertTrue(fixes_store.delete_fix(self.home, item["id"]))
        self.assertIsNone(fixes_store.delete_fix(self.home, item["id"]))
        self.assertEqual(fixes_store.load_fixes(self.home), [])

        for args in (
            ("skill.run", "x", ["browser.click"], "browser.dom_click"),
            ("browser.click", "x", ["browser.click"], "skill.run"),
            ("browser.click", "x", [], "browser.dom_click"),
            ("", "x", ["browser.click"], "browser.dom_click"),
        ):
            with self.assertRaises(fixes_store.FixError) as err:
                fixes_store.record_fix(self.home, *args)
            self.assertEqual(error_code(err.exception), "bad_request")

    def test_fix_routes_and_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = Dispatcher(Path(tmp), transport=FakeTransport())
            try:
                self.assertEqual(disp.dispatch("fixes.list", {})["count"], 0)
                recorded = disp.dispatch("fixes.record", {"method": "browser.select", "target": "picker", "failed_methods": ["browser.select"], "fix_method": "browser.type", "notes": "type it"})
                self.assertEqual(recorded["fix"]["fix_method"], "browser.type")
                found = disp.dispatch("fixes.find", {"method": "browser.select", "target": "picker"})
                self.assertEqual(found["count"], 1)
                fix_id = recorded["fix"]["id"]
                self.assertEqual(disp.dispatch("fixes.delete", {"id": fix_id})["deleted"]["id"], fix_id)
                with self.assertRaises(Exception) as gone:
                    disp.dispatch("fixes.delete", {"id": fix_id})
                self.assertEqual(error_code(gone.exception), "not_found")
                disp.dispatch("features.set", {"feature_id": "E4", "enabled": False})
                with self.assertRaises(Exception) as off:
                    disp.dispatch("fixes.list", {})
                self.assertEqual(error_code(off.exception), "feature_disabled")
                with self.assertRaises(Exception) as off_record:
                    disp.dispatch("fixes.record", {"method": "browser.select", "target": "picker", "failed_methods": ["browser.select"], "fix_method": "browser.type"})
                self.assertEqual(error_code(off_record.exception), "feature_disabled")
            finally:
                disp.shutdown({})


class PluginTests(unittest.TestCase):
    GOOD_V1 = 'def run(args, ctx):\n    ctx.write_text("out.txt", args.get("text", "hi"))\n    return {"ok": True, "result": {"written": ctx.read_text("out.txt"), "files": ctx.list_files()}}\n'
    GOOD_V2 = 'def run(args, ctx):\n    return {"ok": True, "result": {"version": 2}}\n'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sdk_helpers(self):
        docs = plugins.sdk_docs()
        self.assertEqual(docs["ok"], True)
        joined = " ".join(docs["helpers"])
        for name in ("ok", "fail", "require", "PluginContext"):
            self.assertIn(name, joined)
        self.assertEqual(plugin_sdk.require({"a": 3}, "a", int), 3)
        with self.assertRaises(plugin_sdk.PluginError) as missing:
            plugin_sdk.require({}, "a", int)
        self.assertEqual(error_code(missing.exception), "bad_request")
        with self.assertRaises(plugin_sdk.PluginError) as wrong:
            plugin_sdk.require({"a": "text"}, "a", int)
        self.assertEqual(error_code(wrong.exception), "bad_request")
        ctx = plugin_sdk.PluginContext(self.home / "work")
        ctx.write_text("a.txt", "data")
        self.assertEqual(ctx.read_text("a.txt"), "data")
        self.assertEqual(ctx.list_files(), ["a.txt"])
        for bad in ("../escape.txt", "/tmp/escape.txt", "sub/../../escape.txt"):
            with self.assertRaises(plugin_sdk.PluginError):
                ctx.write_text(bad, "nope")
        self.assertFalse((self.home / "escape.txt").exists())

    def test_author_sandbox_test_install_run_rollback(self):
        created = plugins.create_plugin(self.home, "note-writer", self.GOOD_V1, description="writes a note")
        self.assertEqual(created["name"], "note-writer")
        self.assertEqual(created["version"], 1)
        tested = plugins.test_plugin(self.home, "note-writer", {"text": "hello"})
        self.assertTrue(tested["ok"])
        self.assertEqual(tested["result"]["written"], "hello")
        self.assertEqual(plugins.get_plugin(self.home, "note-writer")["source"], "source")

        installed = plugins.install_plugin(self.home, "note-writer")
        self.assertEqual(installed["version"], 1)
        self.assertEqual(installed["backup"], "")
        ran = plugins.run_plugin(self.home, "note-writer", {"text": "again"})
        self.assertTrue(ran["ok"])
        self.assertEqual(ran["result"]["written"], "again")

        plugins.create_plugin(self.home, "note-writer", self.GOOD_V2, description="version two")
        installed2 = plugins.install_plugin(self.home, "note-writer")
        self.assertEqual(installed2["version"], 2)
        self.assertTrue(installed2["backup"].endswith("-v1"))
        self.assertEqual(plugins.run_plugin(self.home, "note-writer")["result"], {"version": 2})
        listed = plugins.list_plugins(self.home)["plugins"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["version"], 2)
        self.assertEqual(listed[0]["installed_version"], 2)
        self.assertEqual(listed[0]["backups"], 1)
        self.assertTrue(listed[0]["authored"] and listed[0]["installed"])

        rolled = plugins.rollback_plugin(self.home, "note-writer")
        self.assertEqual(rolled["version"], 1)
        self.assertEqual(rolled["backups_left"], 0)
        self.assertEqual(plugins.run_plugin(self.home, "note-writer", {"text": "back"})["result"]["written"], "back")
        with self.assertRaises(PluginActionError) as empty:
            plugins.rollback_plugin(self.home, "note-writer")
        self.assertEqual(empty.exception.code, "no_backup")

    def test_sandbox_has_a_clean_environment_and_a_temp_work_folder(self):
        probe = (
            'import os\n'
            'def run(args, ctx):\n'
            '    return {"ok": True, "result": {"home": os.environ.get("JARVIS_HOME"), "secret": os.environ.get("JARVIS_API_TOKEN"), '
            '"cwd": os.getcwd(), "work": ctx.work_dir, "pid": os.getpid()}}\n'
        )
        plugins.create_plugin(self.home, "probe", probe)
        with mock.patch.dict(os.environ, {"JARVIS_HOME": str(self.home), "JARVIS_API_TOKEN": "token-should-not-leak-123"}):
            result = plugins.test_plugin(self.home, "probe")
        self.assertTrue(result["ok"])
        value = result["result"]
        self.assertIsNone(value["home"])
        self.assertIsNone(value["secret"])
        self.assertNotEqual(value["cwd"], str(self.home))
        self.assertNotEqual(value["work"], str(self.home))
        self.assertNotEqual(value["pid"], os.getpid())

        escape = 'def run(args, ctx):\n    ctx.write_text("../escape.txt", "nope")\n    return {"ok": True}\n'
        plugins.create_plugin(self.home, "escape", escape)
        escaped = plugins.test_plugin(self.home, "escape")
        self.assertFalse(escaped["ok"])
        self.assertEqual(escaped["error"]["code"], "plugin_error")
        self.assertNotIn("token-should-not-leak", json.dumps(escaped))

    def test_failed_test_blocks_install_and_slow_plugin_times_out(self):
        broken = 'def run(args, ctx):\n    return {"ok": False, "error": {"code": "nope", "message": "not today"}}\n'
        plugins.create_plugin(self.home, "broken", broken)
        tested = plugins.test_plugin(self.home, "broken")
        self.assertFalse(tested["ok"])
        self.assertEqual(tested["error"]["code"], "nope")
        with self.assertRaises(PluginActionError) as failed:
            plugins.install_plugin(self.home, "broken")
        self.assertEqual(failed.exception.code, "test_failed")
        self.assertFalse((self.home / "plugins" / "broken").exists())
        with self.assertRaises(PluginActionError) as not_installed:
            plugins.run_plugin(self.home, "broken")
        self.assertEqual(not_installed.exception.code, "not_installed")

        slow = 'import time\ndef run(args, ctx):\n    time.sleep(5)\n    return {"ok": True}\n'
        plugins.create_plugin(self.home, "slow", slow)
        with self.assertRaises(PluginActionError) as timed:
            plugins.test_plugin(self.home, "slow", {}, timeout_s=1)
        self.assertEqual(timed.exception.code, "timeout")

        no_entry = 'x = 1\n'
        plugins.create_plugin(self.home, "noentry", no_entry)
        self.assertEqual(plugins.test_plugin(self.home, "noentry")["error"]["code"], "bad_plugin")

        for bad_name in ("1bad", "a", "../x", "Bad Name", ""):
            with self.assertRaises(PluginActionError) as bad:
                plugins.create_plugin(self.home, bad_name, "def run(args, ctx):\n    return {'ok': True}\n")
            self.assertEqual(bad.exception.code, "bad_request")
        with self.assertRaises(PluginActionError) as missing:
            plugins.get_plugin(self.home, "absent")
        self.assertEqual(missing.exception.code, "not_found")

    def test_plugin_routes_and_gating(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = Dispatcher(Path(tmp), transport=FakeTransport())
            try:
                self.assertEqual(disp.dispatch("plugins.list", {})["plugins"], [])
                sdk = disp.dispatch("plugins.sdk", {})
                self.assertIn("PluginContext", " ".join(sdk["helpers"]))
                disp.dispatch("plugins.create", {"name": "route-demo", "code": self.GOOD_V1})
                self.assertTrue(disp.dispatch("plugins.test", {"name": "route-demo", "args": {"text": "x"}})["ok"])
                self.assertEqual(disp.dispatch("plugins.install", {"name": "route-demo"})["version"], 1)
                self.assertEqual(disp.dispatch("plugins.run", {"name": "route-demo", "args": {"text": "y"}})["result"]["written"], "y")
                self.assertIn("def run", disp.dispatch("plugins.get", {"name": "route-demo"})["code"])
                disp.dispatch("plugins.create", {"name": "route-demo", "code": self.GOOD_V2})
                disp.dispatch("plugins.install", {"name": "route-demo"})
                self.assertEqual(disp.dispatch("plugins.rollback", {"name": "route-demo"})["version"], 1)
                disp.dispatch("features.set", {"feature_id": "E5", "enabled": False})
                for method in ("plugins.list", "plugins.sdk", "plugins.install"):
                    with self.assertRaises(Exception) as off:
                        disp.dispatch(method, {"name": "route-demo"})
                    self.assertEqual(error_code(off.exception), "feature_disabled", method)
            finally:
                disp.shutdown({})


class McpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.script = self.root / "fake_mcp.py"
        self.script.write_text(FAKE_MCP, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_configure_validation(self):
        manager = McpManager(self.home)
        bad = [
            "not a list",
            [{"name": "Bad Name", "command": "python"}],
            [{"name": "ok", "command": ""}],
            [{"name": "ok", "command": "python", "args": "not a list"}],
            [{"name": "ok", "command": "python", "args": [1]}],
            [{"name": "ok", "command": "python", "env": {"1BAD": "x"}}],
            [{"name": "same", "command": "python"}, {"name": "same", "command": "python"}],
        ]
        for servers in bad:
            with self.assertRaises(McpError) as err:
                manager.configure(servers)
            self.assertEqual(err.exception.code, "bad_request", servers)
        with self.assertRaises(McpError) as missing:
            manager.tools("absent")
        self.assertEqual(missing.exception.code, "mcp_not_configured")
        self.assertEqual(mcp.load_servers(self.home), [])

    def test_client_tools_call_env_disconnect_and_errors(self):
        manager = McpManager(self.home)
        configured = manager.configure([{"name": "fake", "command": sys.executable, "args": [str(self.script)], "env": {"FAKE_MODE": "yes"}}])
        self.assertEqual(len(configured), 1)
        self.assertFalse(configured[0]["connected"])
        self.assertTrue((self.home / "mcp.json").exists())
        tools = manager.tools("fake")
        self.assertEqual([t["name"] for t in tools], ["echo", "boom", "sleep"])
        self.assertTrue(tools[0]["read_only"])
        self.assertFalse(tools[1]["read_only"])

        echoed = manager.call("fake", "echo", {"text": "hi"})
        self.assertTrue(echoed["ok"])
        payload = json.loads(echoed["content"])
        self.assertEqual(payload["env"], "yes")
        self.assertEqual(payload["args"], {"text": "hi"})
        self.assertTrue(manager.servers()[0]["connected"])

        failed = manager.call("fake", "boom", {})
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["is_error"])
        self.assertIn("it broke", failed["content"])

        after = manager.disconnect("fake")
        self.assertFalse(after[0]["connected"])

        # No environment leak from JARVIS.
        with mock.patch.dict(os.environ, {"JARVIS_HOME": str(self.home), "JARVIS_API_TOKEN": "secret-token-value-123456"}):
            manager.configure([{"name": "clean", "command": sys.executable, "args": [str(self.script)]}])
            clean = manager.call("clean", "echo", {})
        self.assertIsNone(json.loads(clean["content"])["env"])
        manager.close()

        with self.assertRaises(McpError) as start:
            McpManager(self.home).configure([{"name": "gone", "command": str(self.root / "no-such-binary")}])
            McpManager(self.home).tools("gone")
        self.assertEqual(start.exception.code, "mcp_start_failed")

    def test_client_timeout(self):
        client = McpStdioClient("fake", sys.executable, [str(self.script)], timeout=0.6)
        try:
            self.assertIn("protocol_version", client.initialize())
            with self.assertRaises(McpError) as slow:
                client.call_tool("sleep", {})
            self.assertEqual(slow.exception.code, "mcp_timeout")
        finally:
            client.close()

    def test_own_stdio_server_handles_requests_and_respects_switches(self):
        skills_store.record_skill(self.home, "Send note", [{"method": "browser.open_tab", "args": {"url": "https://example.com"}}])
        fixes_store.record_fix(self.home, "browser.select", "picker", ["browser.select"], "browser.type")
        plugins.create_plugin(self.home, "demo", "def run(args, ctx):\n    return {'ok': True}\n")

        init = mcp.handle_request(self.home, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init["result"]["serverInfo"]["name"], "jarvis")
        self.assertIsNone(mcp.handle_request(self.home, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(mcp.handle_request(self.home, {"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})

        listed = mcp.handle_request(self.home, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(names, ["jarvis.skills.list", "jarvis.skills.get", "jarvis.fixes.list", "jarvis.plugins.list"])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in listed["result"]["tools"]))

        def call(name, args=None, rid=9):
            return mcp.handle_request(self.home, {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})

        skills = call("jarvis.skills.list")["result"]
        self.assertFalse(skills["isError"])
        self.assertEqual(json.loads(skills["content"][0]["text"])["skills"][0]["name"], "Send note")
        got = call("jarvis.skills.get", {"name": "Send note"})["result"]
        self.assertEqual(json.loads(got["content"][0]["text"])["skill"]["steps"][0]["method"], "browser.open_tab")
        missing = call("jarvis.skills.get", {"name": "absent"})["result"]
        self.assertTrue(missing["isError"])
        self.assertEqual(json.loads(missing["content"][0]["text"])["error"]["code"], "not_found")
        fix_list = call("jarvis.fixes.list", {"method": "browser.select"})["result"]
        self.assertEqual(len(json.loads(fix_list["content"][0]["text"])["fixes"]), 1)
        plugins_list = call("jarvis.plugins.list")["result"]
        self.assertEqual(json.loads(plugins_list["content"][0]["text"])["plugins"][0]["name"], "demo")
        self.assertTrue(call("jarvis.nope")["result"]["isError"])
        self.assertEqual(mcp.handle_request(self.home, {"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"], -32601)
        self.assertEqual(mcp.handle_request(self.home, {"id": 5})["error"]["code"], -32600)

        # Switch off: the related read-only tools disappear.
        from jarvis_ai.features import FeatureStore
        FeatureStore(self.home).set("E2", False)
        FeatureStore(self.home).set("E4", False)
        FeatureStore(self.home).set("E5", False)
        off = mcp.handle_request(self.home, {"jsonrpc": "2.0", "id": 6, "method": "tools/list"})
        self.assertEqual(off["result"]["tools"], [])
        self.assertTrue(call("jarvis.skills.list")["result"]["isError"])

        # The serve loop reads newline JSON and writes one reply per request.
        out = io.StringIO()
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            "{not json",
        ]) + "\n"
        mcp.serve(self.home, inp=io.StringIO(lines), out=out)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(replies), 3)
        self.assertEqual(replies[1]["result"]["tools"], [])
        self.assertEqual(replies[2]["error"]["code"], -32700)

    def test_stdio_server_module_and_sidecar_routes(self):
        env = dict(os.environ)
        env.update({"PYTHONPATH": str(REPO / "python"), "JARVIS_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"})
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]) + "\n"
        proc = subprocess.run([sys.executable, "-m", "jarvis_ai.mcp", "--serve", "--home", str(self.home)], input=lines, capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(replies), 2)
        self.assertEqual(len(replies[1]["result"]["tools"]), 4)

        disp = Dispatcher(self.home, transport=FakeTransport())
        try:
            self.assertEqual(disp.dispatch("mcp.servers", {})["servers"], [])
            configured = disp.dispatch("mcp.configure", {"servers": [{"name": "fake", "command": sys.executable, "args": [str(self.script)], "env": {"FAKE_MODE": "sidecar"}}]})
            self.assertEqual(configured["servers"][0]["name"], "fake")
            self.assertEqual(disp.dispatch("mcp.servers", {})["servers"][0]["connected"], False)
            tools = disp.dispatch("mcp.tools", {"server": "fake"})
            self.assertEqual([t["name"] for t in tools["tools"]], ["echo", "boom", "sleep"])
            called = disp.dispatch("mcp.call", {"server": "fake", "tool": "echo", "arguments": {"x": 1}})
            self.assertTrue(called["ok"])
            self.assertEqual(json.loads(called["content"])["env"], "sidecar")
            self.assertEqual(disp.dispatch("mcp.disconnect", {"server": "fake"})["servers"][0]["connected"], False)
            with self.assertRaises(Exception) as unknown:
                disp.dispatch("mcp.call", {"server": "absent", "tool": "echo"})
            self.assertEqual(error_code(unknown.exception), "mcp_not_configured")
            disp.dispatch("features.set", {"feature_id": "E6", "enabled": False})
            for method in ("mcp.servers", "mcp.configure", "mcp.tools", "mcp.call", "mcp.disconnect"):
                with self.assertRaises(Exception) as off:
                    disp.dispatch(method, {"server": "fake", "tool": "echo"})
                self.assertEqual(error_code(off.exception), "feature_disabled", method)
        finally:
            disp.shutdown({})


class LocalApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env_token = os.environ.pop("JARVIS_API_TOKEN", None)
        cfg = default_config()
        for provider in cfg["providers"]:
            if provider["id"] == "openai":
                provider.update({"type": "openai_compatible", "base_url": "https://api.openai.com/v1", "models": ["gpt-4o-mini"], "keys": [{"id": "k1", "value": "sk-test-123456", "label": ""}]})
        ConfigStore(self.home).save(cfg)
        self.disp = Dispatcher(self.home, transport=FakeTransport())
        self.port = 0

    def tearDown(self):
        try:
            self.disp.dispatch("api.stop", {})
        except Exception:
            pass
        self.disp.shutdown({})
        if self.env_token is not None:
            os.environ["JARVIS_API_TOKEN"] = self.env_token
        else:
            os.environ.pop("JARVIS_API_TOKEN", None)
        self.tmp.cleanup()

    def start(self, **params):
        status = self.disp.dispatch("api.start", params)
        self.port = status["port"]
        return status

    def http(self, method, path, token=None, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        req = urllib_request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if token is not None:
            req.add_header("Authorization", "Bearer " + token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib_open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib_error() as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_token_is_local_only_and_never_returned(self):
        before = self.disp.dispatch("api.status", {})
        self.assertFalse(before["running"])
        status = self.start(port=0)
        self.assertTrue(status["running"])
        self.assertEqual(status["host"], "127.0.0.1")
        self.assertGreater(status["port"], 0)
        self.assertTrue(status["token_path"].endswith("api_token"))
        token = (self.home / "api_token").read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(token), 20)
        self.assertNotIn("token", status)
        self.assertNotIn(token, json.dumps(status))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.home / "api_token").stat().st_mode), 0o600)
        again = self.disp.dispatch("api.status", {})
        self.assertTrue(again["running"])
        self.assertEqual(again["port"], self.port)
        self.assertNotIn(token, json.dumps(again))

        # Same server on a second api.start call keeps the port.
        self.assertEqual(self.disp.dispatch("api.start", {"port": 0})["port"], self.port)

        stopped = self.disp.dispatch("api.stop", {})
        self.assertFalse(stopped["running"])
        self.assertFalse(self.disp.dispatch("api.status", {})["running"])
        stopped_again = self.disp.dispatch("api.stop", {})
        self.assertFalse(stopped_again["running"])

    def test_auth_endpoints_and_errors(self):
        status = self.start(port=0)
        token = (self.home / "api_token").read_text(encoding="utf-8").strip()

        for headers in (None, "wrong-token", "Bearer", "Basic abc"):
            req = urllib_request(f"http://127.0.0.1:{self.port}/health")
            if headers:
                req.add_header("Authorization", headers)
            with self.assertRaises(urllib_error()) as denied:
                urllib_open(req, timeout=10)
            self.assertEqual(denied.exception.code, 401)
            self.assertEqual(json.loads(denied.exception.read().decode())["error"]["code"], "unauthorized")

        self.assertEqual(self.http("GET", "/health", token), (200, {"ok": True, "status": "ok"}))
        code, info = self.http("GET", "/v1/status", token)
        self.assertEqual(code, 200)
        self.assertTrue(info["ok"])
        self.assertGreater(info["enabled_features"], 0)
        self.assertFalse(info["stopped"])

        # Skills over HTTP.
        code, saved = self.http("POST", "/v1/skills", token, {"name": "API skill", "steps": [{"method": "browser.open_tab", "target": "example.com", "args": {"url": "https://example.com"}}]})
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["skill"]["name"], "API skill")
        code, listed = self.http("GET", "/v1/skills", token)
        self.assertEqual(code, 200)
        self.assertEqual(listed["count"], 1)
        code, bad = self.http("POST", "/v1/skills", token, {"name": "Bad", "steps": []})
        self.assertEqual((code, bad["error"]["code"]), (400, "bad_request"))
        code, bad_json = self.http("POST", "/v1/skills", token, raw=b"{broken")
        self.assertEqual((code, bad_json["error"]["code"]), (400, "bad_json"))
        code, not_object = self.http("POST", "/v1/skills", token, raw=b"[1, 2]")
        self.assertEqual((code, not_object["error"]["code"]), (400, "bad_request"))

        # A body over the size cap is refused before it is read.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/v1/skills")
            conn.putheader("Authorization", "Bearer " + token)
            conn.putheader("Content-Length", str(2_000_000))
            conn.endheaders()
            response = conn.getresponse()
            self.assertEqual(response.status, 413)
            self.assertEqual(json.loads(response.read().decode())["error"]["code"], "too_large")
        finally:
            conn.close()

        # Fixes over HTTP.
        self.disp.dispatch("fixes.record", {"method": "browser.select", "target": "picker", "failed_methods": ["browser.select"], "fix_method": "browser.type"})
        code, fixes = self.http("GET", "/v1/fixes?method=browser.select", token)
        self.assertEqual(code, 200)
        self.assertEqual(fixes["count"], 1)
        self.assertEqual(self.http("GET", "/v1/fixes", token)[1]["count"], 1)

        # Stop and resume.
        code, stopped = self.http("POST", "/v1/stop", token, {})
        self.assertEqual(code, 200)
        self.assertTrue(stopped["stopped"])
        self.assertTrue(self.http("GET", "/v1/status", token)[1]["stopped"])
        code, resumed = self.http("POST", "/v1/resume", token, {})
        self.assertEqual(code, 200)
        self.assertFalse(resumed["stopped"])

        # Unknown path and wrong method are 404, never a traceback.
        code, nope = self.http("GET", "/v1/nope", token)
        self.assertEqual((code, nope["error"]["code"]), (404, "not_found"))
        self.assertEqual(self.http("GET", "/v1/chat", token)[0], 404)
        self.assertEqual(self.http("POST", "/health", token, {})[0], 404)

        # Turning a switch off closes the related endpoint at once.
        self.disp.dispatch("features.set", {"feature_id": "E2", "enabled": False})
        code, off = self.http("GET", "/v1/skills", token)
        self.assertEqual((code, off["error"]["code"]), (403, "feature_disabled"))
        self.disp.dispatch("features.set", {"feature_id": "E2", "enabled": True})

        # Chat calls the routed provider.
        code, chat = self.http("POST", "/v1/chat", token, {"message": "hello"})
        self.assertEqual(code, 200, chat)
        self.assertEqual(chat["content"], "Hello from the fake model.")
        code, missing = self.http("POST", "/v1/chat", token, {"message": ""})
        self.assertEqual((code, missing["error"]["code"]), (400, "bad_request"))

    def test_env_token_short_token_and_switch_gating(self):
        long_token = "test-token-abcdefghijklmnop"
        with mock.patch.dict(os.environ, {"JARVIS_API_TOKEN": long_token}):
            other = tempfile.TemporaryDirectory()
            disp = Dispatcher(Path(other.name), transport=FakeTransport())
            try:
                status = disp.dispatch("api.start", {"port": 0})
                self.assertEqual(status["token_path"], "")
                self.assertFalse((Path(other.name) / "api_token").exists())
                port = status["port"]
                req = urllib_request(f"http://127.0.0.1:{port}/health")
                req.add_header("Authorization", "Bearer " + long_token)
                with urllib_open(req, timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                disp.dispatch("api.stop", {})
            finally:
                disp.shutdown({})
                other.cleanup()
        with mock.patch.dict(os.environ, {"JARVIS_API_TOKEN": "short"}):
            with self.assertRaises(Exception) as short:
                self.disp.dispatch("api.start", {"port": 0})
            self.assertEqual(error_code(short.exception), "bad_request")
        self.assertEqual(self.disp.dispatch("api.status", {})["running"], False)

        self.disp.dispatch("features.set", {"feature_id": "E6", "enabled": False})
        for method in ("api.start", "api.stop", "api.status"):
            with self.assertRaises(Exception) as off:
                self.disp.dispatch(method, {})
            self.assertEqual(error_code(off.exception), "feature_disabled", method)
        with self.assertRaises(LocalApiError):
            LocalApiServer(self.home, {}, token="short")


def urllib_request(*args, **kwargs):
    import urllib.request
    return urllib.request.Request(*args, **kwargs)


def urllib_open(*args, **kwargs):
    import urllib.request
    return urllib.request.urlopen(*args, **kwargs)


def urllib_error():
    import urllib.error
    return urllib.error.HTTPError


if __name__ == "__main__":
    unittest.main()
