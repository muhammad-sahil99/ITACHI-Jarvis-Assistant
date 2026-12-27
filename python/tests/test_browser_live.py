"""Group B live browser checks against a real Chromium and a local test site.

These tests skip when Playwright or Chromium is not installed. To run them:
set JARVIS_CHROMIUM_PATH (optional custom Chromium), JARVIS_CHROMIUM_ARGS (extra
flags) and install the browser with `playwright install chromium`.
"""
import json
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from jarvis_ai.automation.service import ActionError, AutomationService

try:
    import playwright  # noqa: F401
    HAVE_PLAYWRIGHT = True
except Exception:
    HAVE_PLAYWRIGHT = False

PAGES = {
    "/": """<!doctype html><title>Home</title><h1>Home</h1>
<button aria-label="Go" onclick="const c=document.getElementById('count'); c.textContent=Number(c.textContent)+1">Go</button>
<div id="count">0</div>
<input type="checkbox" aria-label="Agree">
<input type="file" aria-label="Choose file">
<table aria-label="Prices"><thead><tr><th>Name</th><th>Qty</th></tr></thead><tbody><tr><td>Apple</td><td>2</td></tr><tr><td>Banana</td><td>3</td></tr></tbody></table>
<ul aria-label="Fruits"><li>Apple</li><li>Banana</li></ul>
<canvas aria-label="Draw" width="200" height="100" style="border:1px solid black"></canvas>
<div id="cvout">none</div>
<a href="/file.txt" download="report.txt" aria-label="Download file">Download</a>
<div aria-label="Drag me" style="width:60px;height:30px;background:#ccc">src</div>
<div aria-label="Drop here" style="width:120px;height:60px;background:#eee">dst</div>
<div id="dropout">no</div>
<script>
document.addEventListener('mouseup', (e) => { if (e.target && e.target.getAttribute && e.target.getAttribute('aria-label') === 'Drop here') document.getElementById('dropout').textContent = 'dropped'; });
document.querySelector('canvas').addEventListener('click', (e) => { const r = e.target.getBoundingClientRect(); document.getElementById('cvout').textContent = Math.round(e.clientX - r.x) + ',' + Math.round(e.clientY - r.y); });
fetch('/api/items').catch(() => {});
</script>""",
    "/frame": """<!doctype html><title>Frame</title><iframe src="/inside" width="300" height="100"></iframe>""",
    "/inside": """<!doctype html><button aria-label="Inside" onclick="document.getElementById('r').textContent='clicked'">Inside</button><div id="r">no</div>""",
    "/shadow": """<!doctype html><title>Shadow</title><div id="host"></div><script>
const h = document.getElementById('host'); const r = h.attachShadow({mode:'open'});
r.innerHTML = '<button aria-label="Shadow Button">Shadow</button><span id="out">no</span>';
r.querySelector('button').addEventListener('click', () => r.getElementById('out').textContent = 'yes');
</script>""",
    "/table2": """<!doctype html><title>Rows</title><table aria-label="Records"><thead><tr><th>Item</th><th>Value</th></tr></thead><tbody id="tb"><tr><td>A</td><td>1</td></tr></tbody></table><button aria-label="Next page" onclick="document.getElementById('tb').innerHTML='<tr><td>B</td><td>2</td></tr><tr><td>C</td><td>3</td></tr>'; this.remove();">Next</button>""",
    "/captcha": """<!doctype html><title>Check</title><div>Complete the security check to continue</div><button aria-label="Go">Go</button>""",
    "/slow": """<!doctype html><title>Slow</title><button aria-label="Later" onclick="setTimeout(() => document.getElementById('late').textContent='done', 200)">Later</button><div id="late">wait</div>""",
    "/limited": """<!doctype html><title>Limited</title><button aria-label="Go">Go</button>""",
    "/plain": """<!doctype html><title>Plain</title>""",
}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/file.txt":
            body, ctype, code = b"hello download", "text/plain", 200
        elif path == "/api/items":
            body, ctype, code = b'{"items": [1, 2]}', "application/json", 200
        elif path == "/limited":
            body, ctype, code = PAGES["/limited"].encode(), "text/html; charset=utf-8", 429
        elif path in PAGES:
            body, ctype, code = PAGES[path].encode(), "text/html; charset=utf-8", 200
        else:
            body, ctype, code = b"not found", "text/plain", 404
        self.send_response(code)
        if code == 429:
            self.send_header("Retry-After", "7")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@unittest.skipUnless(HAVE_PLAYWRIGHT, "Playwright is not installed; live browser tests are skipped")
class LiveBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.home = Path(cls.tmp.name)
        (cls.home / "pacing.json").write_text(json.dumps({"default": {"min_interval_s": 0.02}}), encoding="utf-8")
        cls.upload_file = cls.home / "up.txt"
        cls.upload_file.write_text("upload body", encoding="utf-8")
        cls.server = ThreadingHTTPServer(("0.0.0.0", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.events = []
        cls.auto = AutomationService(cls.home, emit=lambda name, data: cls.events.append((name, data)))
        cls.browser = cls.auto.browser()
        try:
            cls.browser.list_tabs()
        except Exception as exc:
            cls.auto.close()
            cls.server.shutdown()
            cls.server.server_close()
            cls.tmp.cleanup()
            raise unittest.SkipTest(f"Chromium is not usable here: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.auto.close()
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.events.clear()

    def tearDown(self):
        for tab in self.browser.list_tabs():
            try:
                self.browser.close_tab(tab["tab_id"])
            except Exception:
                pass

    def _x(self, method, args):
        return self.auto.execute(method, args)

    def _open(self, path, worker="A", host="127.0.0.1"):
        return self._x("browser.open_tab", {"url": f"http://{host}:{self.port}{path}", "worker": worker})

    def _read(self, tab_id, worker="A"):
        return self._x("browser.read", {"tab_id": tab_id, "worker": worker})["text"]

    def _wait_for(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        return predicate()

    def test_click_check_hover_drag_canvas_upload_and_download(self):
        tid = self._open("/")["tab_id"]
        self._x("browser.click", {"tab_id": tid, "name": "Go", "worker": "A"})
        self.assertIn("Go 1", self._read(tid))

        first = self._x("browser.check", {"tab_id": tid, "name": "Agree", "checked": True, "worker": "A"})
        self.assertTrue(first["changed"])
        second = self._x("browser.check", {"tab_id": tid, "name": "Agree", "checked": True, "worker": "A"})
        self.assertFalse(second["changed"])
        self.assertTrue(second["checked"])

        self.assertTrue(self._x("browser.hover", {"tab_id": tid, "name": "Go", "worker": "A"})["ok"])
        self._x("browser.drag", {"tab_id": tid, "from": "Drag me", "to": "Drop here", "worker": "A"})
        self.assertIn("dropped", self._read(tid))

        self._x("browser.canvas_click", {"tab_id": tid, "name": "Draw", "x": 50, "y": 25, "worker": "A"})
        self.assertRegex(self._read(tid), r"50,2[45]")  # a 1px border may shift the page point by one pixel

        uploaded = self._x("browser.upload", {"tab_id": tid, "name": "Choose file", "files": [str(self.upload_file)], "worker": "A"})
        self.assertEqual(uploaded["files"], ["up.txt"])
        self.assertEqual(uploaded["count"], 1)

        self._x("browser.click", {"tab_id": tid, "name": "Download file", "worker": "A"})
        downloads = self._wait_for(lambda: self._x("browser.downloads", {})["downloads"])
        self.assertTrue(downloads, "the download was not recorded")
        saved = Path(downloads[0]["path"])
        self.assertEqual(saved.name, "report.txt")
        self.assertEqual(saved.read_text(encoding="utf-8"), "hello download")
        self.assertIn("browser-profiles", str(saved))

    def test_iframe_shadow_dom_and_new_window(self):
        fid = self._open("/frame")["tab_id"]
        self._x("browser.click", {"tab_id": fid, "name": "Inside", "worker": "A"})
        self.assertIn("Inside clicked", self._read(fid))

        sid = self._open("/shadow")["tab_id"]
        self._x("browser.click", {"tab_id": sid, "name": "Shadow Button", "worker": "A"})
        self.assertIn("yes", self._read(sid))

        win = self._x("browser.open_window", {"url": self.base + "/plain", "worker": "A"})
        self.assertEqual(win["title"], "Plain")
        self.assertEqual(win["window"], "window-1")
        tabs = self._x("browser.list_tabs", {"window": "window-1"})["tabs"]
        self.assertEqual([t["tab_id"] for t in tabs], [win["tab_id"]])

    def test_tab_leases_groups_history_bookmarks_and_zoom(self):
        tid = self._open("/", worker="A")["tab_id"]
        with self.assertRaises(ActionError) as busy:
            self._x("browser.click", {"tab_id": tid, "name": "Go", "worker": "B"})
        self.assertEqual(busy.exception.code, "tab_busy")

        self._x("browser.release_tab", {"tab_id": tid, "worker": "A"})
        self._x("browser.click", {"tab_id": tid, "name": "Go", "worker": "B"})
        with self.assertRaises(ActionError) as wrong:
            self._x("browser.release_tab", {"tab_id": tid, "worker": "A"})
        self.assertEqual(wrong.exception.code, "tab_busy")
        self._x("browser.release_tab", {"tab_id": tid, "worker": "B"})

        self._x("browser.tab_group", {"tab_id": tid, "group": "work", "worker": "A"})
        grouped = self._x("browser.list_tabs", {"group": "work"})["tabs"]
        self.assertEqual([t["tab_id"] for t in grouped], [tid])

        self._x("browser.navigate", {"tab_id": tid, "url": self.base + "/plain", "worker": "A"})
        back = self._x("browser.history", {"tab_id": tid, "action": "back", "worker": "A"})
        self.assertEqual(back["title"], "Home")
        forward = self._x("browser.history", {"tab_id": tid, "action": "forward", "worker": "A"})
        self.assertEqual(forward["title"], "Plain")

        added = self._x("browser.bookmarks", {"action": "add", "name": "Home page", "url": self.base + "/"})
        self.assertIn("Home page", [b["name"] for b in added["bookmarks"]])
        listed = self._x("browser.bookmarks", {"action": "list"})
        self.assertEqual([b["name"] for b in listed["bookmarks"]], ["Home page"])
        removed = self._x("browser.bookmarks", {"action": "remove", "name": "Home page"})
        self.assertEqual(removed["bookmarks"], [])

        zoom = self._x("browser.zoom", {"tab_id": tid, "level": 1.5, "worker": "A"})
        self.assertAlmostEqual(zoom["scale"], 1.5, places=2)
        zoom = self._x("browser.zoom", {"tab_id": tid, "level": 1.0, "worker": "A"})
        self.assertAlmostEqual(zoom["scale"], 1.0, places=2)

    def test_tables_lists_exports_and_pagination(self):
        tid = self._open("/")["tab_id"]
        table = self._x("browser.extract_table", {"tab_id": tid, "table": "Prices", "worker": "A"})
        self.assertEqual(table["rows"], [["Name", "Qty"], ["Apple", "2"], ["Banana", "3"]])
        self.assertEqual(table["row_count"], 3)

        csv_out = self._x("browser.extract_table", {"tab_id": tid, "format": "csv", "worker": "A"})
        self.assertIn("Apple,2", Path(csv_out["file"]).read_text(encoding="utf-8").replace("\r\n", "\n"))
        xlsx_out = self._x("browser.extract_table", {"tab_id": tid, "format": "xlsx", "worker": "A"})
        with zipfile.ZipFile(xlsx_out["file"]) as zf:
            self.assertIn("Banana", zf.read("xl/worksheets/sheet1.xml").decode("utf-8"))

        listed = self._x("browser.extract_list", {"tab_id": tid, "list": "Fruits", "worker": "A"})
        self.assertEqual(listed["items"], ["Apple", "Banana"])

        pid = self._open("/table2")["tab_id"]
        pages = self._x("browser.extract_paginated", {"tab_id": pid, "next": "Next page", "max_pages": 5, "worker": "A"})
        self.assertEqual(pages["pages"], 2)
        self.assertEqual(pages["stopped"], "no_next")
        self.assertEqual(pages["rows"], [["Item", "Value"], ["A", "1"], ["B", "2"], ["C", "3"]])

    def test_watch_network_target_plan_captcha_and_rate_limit(self):
        tid = self._open("/")["tab_id"]
        watcher = self._x("browser.watch_add", {"tab_id": tid, "selector": "#count", "label": "count", "interval_s": 1, "worker": "A"})
        self._x("browser.click", {"tab_id": tid, "name": "Go", "worker": "A"})
        changed = self._wait_for(lambda: [e[1] for e in self.events if e[0] == "browser.watch" and e[1].get("event") == "changed"], 5.0)
        self.assertTrue(changed, "the page watcher did not report the change")
        self.assertEqual(changed[0]["previous"], "0")
        self.assertEqual(changed[0]["current"], "1")
        watched = self._x("browser.watch_list", {})["watchers"]
        self.assertEqual([w["watcher_id"] for w in watched], [watcher["watcher_id"]])
        self._x("browser.watch_remove", {"watcher_id": watcher["watcher_id"]})
        self.assertEqual(self._x("browser.watch_list", {})["watchers"], [])

        traffic = self._x("browser.network", {"tab_id": tid, "pattern": "api", "worker": "A"})
        self.assertTrue(any(r["path"] == "/api/items" for r in traffic["requests"]))
        for request in traffic["requests"]:
            self.assertNotIn("headers", request)
            self.assertNotIn("body", request)
            self.assertNotIn("?", request["path"])

        plan = self._x("browser.target_plan", {"tab_id": tid, "name": "Go", "worker": "A"})
        steps = [s["step"] for s in plan["order"]]
        self.assertEqual(steps[0], "dom")
        self.assertEqual(steps[-1], "ask")
        skipped = {s["step"]: s["reason"] for s in plan["skipped"]}
        self.assertIn("not built yet", skipped["vision"])

        cid = self._open("/captcha")["tab_id"]
        saw = self._x("browser.open_tab", {"url": self.base + "/captcha", "worker": "A"})
        self.assertEqual(saw.get("challenge", {}).get("kind"), "robot_check")
        with self.assertRaises(ActionError) as blocked:
            self._x("browser.click", {"tab_id": cid, "name": "Go", "worker": "A"})
        self.assertEqual(blocked.exception.code, "challenge_required")

        lid = self._open("/limited", host="127.0.0.2")["tab_id"]
        with self.assertRaises(ActionError) as limited:
            self._x("browser.click", {"tab_id": lid, "name": "Go", "worker": "A"})
        self.assertEqual(limited.exception.code, "rate_limited")

    def test_site_pacing_waits_between_actions(self):
        with tempfile.TemporaryDirectory() as other:
            home = Path(other)
            (home / "pacing.json").write_text(json.dumps({"default": {"min_interval_s": 0.8}}), encoding="utf-8")
            service = AutomationService(home)
            try:
                tab = service.execute("browser.open_tab", {"url": self.base + "/slow", "worker": "A"})
                started = time.time()
                service.execute("browser.click", {"tab_id": tab["tab_id"], "name": "Later", "worker": "A"})
                service.execute("browser.click", {"tab_id": tab["tab_id"], "name": "Later", "worker": "A"})
                elapsed = time.time() - started
                self.assertGreaterEqual(elapsed, 1.0)
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()
