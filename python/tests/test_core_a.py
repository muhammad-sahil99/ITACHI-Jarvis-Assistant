"""Group A (core and control) checks that run on Linux: files, terminal, office scripts, UIA helpers, vision and gating."""
import base64
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

from jarvis_ai import files, office
from jarvis_ai.automation import images, uia, windows
from jarvis_ai.automation.service import ActionError, AutomationService
from jarvis_ai.config import ConfigStore, default_config
from jarvis_ai.providers import HttpResponse, ProviderError, ProviderService
from jarvis_ai.sidecar import Dispatcher
from jarvis_ai.terminal import TerminalError, TerminalManager, marker_command


class FakeTransport:
    def __init__(self, payload=None):
        self.requests = []
        self.payload = payload or {"choices": [{"message": {"content": "I see a test image."}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    def request(self, method, url, headers=None, json_body=None, timeout=60.0):
        self.requests.append({"method": method, "url": url, "headers": headers or {}, "body": json_body})
        return HttpResponse(200, {}, self.payload, "")


def _provider_service(home: Path, typ: str, model: str, base_url: str, transport: FakeTransport) -> ProviderService:
    cfg = default_config()
    for p in cfg["providers"]:
        if p["id"] == "openai":
            p.update({"type": typ, "base_url": base_url, "models": [model], "keys": [{"id": "k1", "value": "sk-test-123456", "label": ""}]})
    ConfigStore(home).save(cfg)
    return ProviderService(ConfigStore(home), transport=transport)


class FileActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.old_xdg = os.environ.get("XDG_DATA_HOME")
        os.environ["XDG_DATA_HOME"] = str(self.root / "data")

    def tearDown(self):
        if self.old_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self.old_xdg
        self.tmp.cleanup()

    def test_write_read_edit_insert_and_verify(self):
        p = self.work / "note.txt"
        w = files.write_file(str(p), "one\ntwo\nthree\n")
        self.assertEqual(w["bytes"], 14)
        self.assertTrue(files.verify_action("file.write", {"path": str(p), "content": "one\ntwo\nthree\n"}, w)["verified"])
        r = files.read_file(str(p), 2, 3)
        self.assertEqual([x["text"] for x in r["lines"]], ["two", "three"])
        self.assertTrue(files.verify_action("file.read", {"path": str(p), "start_line": 2, "end_line": 3}, r)["verified"])
        e = files.edit_lines(str(p), 2, 2, "TWO")
        self.assertEqual(e["new_total_lines"], 3)
        self.assertEqual(p.read_text(encoding="utf-8"), "one\nTWO\nthree\n")
        self.assertTrue(files.verify_action("file.edit", {"path": str(p), "start_line": 2, "end_line": 2, "content": "TWO"}, e)["verified"])
        # end = start - 1 inserts before the start line.
        ins = files.edit_lines(str(p), 2, 1, "inserted")
        self.assertEqual(p.read_text(encoding="utf-8"), "one\ninserted\nTWO\nthree\n")
        self.assertTrue(files.verify_action("file.edit", {"path": str(p), "start_line": 2, "end_line": 1, "content": "inserted"}, ins)["verified"])
        # Empty content deletes the range.
        files.edit_lines(str(p), 2, 2, "")
        self.assertEqual(p.read_text(encoding="utf-8"), "one\nTWO\nthree\n")
        # Append keeps old text.
        a = files.write_file(str(p), "four\n", append=True)
        self.assertTrue(files.verify_action("file.write", {"path": str(p), "content": "four\n", "append": True}, a)["verified"])
        self.assertTrue(p.read_text(encoding="utf-8").endswith("three\nfour\n"))
        # A changed file fails read-back.
        p.write_text("changed", encoding="utf-8")
        self.assertFalse(files.verify_action("file.write", {"path": str(p), "content": "one\nTWO\nthree\nfour\n"}, a)["verified"])

    def test_read_limits_and_errors(self):
        p = self.work / "big.txt"
        p.write_text("\n".join(f"line {i}" for i in range(1, 501)) + "\n", encoding="utf-8")
        r = files.read_file(str(p), 1, 500)
        self.assertEqual(len(r["lines"]), files.MAX_LINE_RANGE)
        self.assertTrue(r["truncated"])
        with self.assertRaises(files.FileActionError) as err:
            files.read_file(str(self.work / "missing.txt"))
        self.assertEqual(err.exception.code, "not_found")
        (self.work / "bin.dat").write_bytes(b"\x00\x01\x02")
        with self.assertRaises(files.FileActionError) as err:
            files.read_file(str(self.work / "bin.dat"))
        self.assertEqual(err.exception.code, "binary_file")
        with self.assertRaises(files.FileActionError) as err:
            files.write_file(str(self.work / "huge.txt"), "x" * (files.MAX_WRITE_BYTES + 1))
        self.assertEqual(err.exception.code, "too_large")
        with self.assertRaises(files.FileActionError) as err:
            files.edit_lines(str(p), 10, 5, "x")
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(files.FileActionError) as err:
            files.write_file(str(self.work / "no" / "parent.txt"), "x")
        self.assertEqual(err.exception.code, "no_parent")
        files.write_file(str(self.work / "no" / "parent.txt"), "x", make_dirs=True)
        self.assertTrue((self.work / "no" / "parent.txt").exists())

    def test_copy_move_rename_and_verify(self):
        src = self.work / "a.txt"
        src.write_text("alpha\n", encoding="utf-8")
        c = files.copy_path(str(src), str(self.work / "b.txt"))
        self.assertTrue(files.verify_action("file.copy", {"source": str(src), "dest": str(self.work / "b.txt")}, c)["verified"])
        with self.assertRaises(files.FileActionError) as err:
            files.copy_path(str(src), str(self.work / "b.txt"))
        self.assertEqual(err.exception.code, "exists")
        files.copy_path(str(src), str(self.work / "b.txt"), overwrite=True)
        m = files.move_path(str(self.work / "b.txt"), str(self.work / "c.txt"))
        self.assertTrue(files.verify_action("file.move", {"source": str(self.work / "b.txt"), "dest": str(self.work / "c.txt")}, m)["verified"])
        self.assertFalse((self.work / "b.txt").exists())
        r = files.rename_path(str(self.work / "c.txt"), "d.txt")
        self.assertTrue(files.verify_action("file.rename", {"path": str(self.work / "c.txt"), "name": "d.txt"}, r)["verified"])
        self.assertTrue((self.work / "d.txt").exists())
        for bad in ("../x.txt", "a/b.txt", "..", ""):
            with self.assertRaises(files.FileActionError) as err:
                files.rename_path(str(self.work / "d.txt"), bad)
            self.assertEqual(err.exception.code, "bad_request")
        # Folder copy and move.
        folder = self.work / "dir"
        folder.mkdir()
        (folder / "x.txt").write_text("x", encoding="utf-8")
        fc = files.copy_path(str(folder), str(self.work / "dir2"))
        self.assertTrue(files.verify_action("file.copy", {"source": str(folder), "dest": str(self.work / "dir2")}, fc)["verified"])
        fm = files.move_path(str(self.work / "dir2"), str(self.work / "dir3"))
        self.assertTrue(files.verify_action("file.move", {"source": str(self.work / "dir2"), "dest": str(self.work / "dir3")}, fm)["verified"])

    def test_delete_uses_trash_and_refuses_protected_paths(self):
        p = self.work / "trash-me.txt"
        p.write_text("bye", encoding="utf-8")
        d = files.delete_path(str(p))
        self.assertTrue(d["recycled"])
        self.assertFalse(p.exists())
        trash_path = Path(d["trash_path"])
        self.assertTrue(trash_path.exists())
        info = trash_path.parent.parent / "info" / (trash_path.name + ".trashinfo")
        self.assertTrue(info.exists())
        text = info.read_text(encoding="utf-8")
        self.assertIn("[Trash Info]", text)
        self.assertIn("DeletionDate=", text)
        self.assertTrue(files.verify_action("file.delete", {"path": str(p)}, d)["verified"])
        # Second file with the same name gets a new trash name.
        p.write_text("again", encoding="utf-8")
        d2 = files.delete_path(str(p))
        self.assertNotEqual(d2["trash_path"], d["trash_path"])
        # Permanent delete.
        q = self.work / "gone.txt"
        q.write_text("x", encoding="utf-8")
        perm = files.delete_path(str(q), recycle=False)
        self.assertFalse(perm["recycled"])
        self.assertFalse(q.exists())
        for protected in ("/", str(Path.home())):
            with self.assertRaises(files.FileActionError) as err:
                files.delete_path(protected)
            self.assertEqual(err.exception.code, "protected_path")
        with self.assertRaises(files.FileActionError) as err:
            files.delete_path(str(self.work / "missing.txt"))
        self.assertEqual(err.exception.code, "not_found")

    def test_list_and_search_by_name_and_content(self):
        (self.work / "alpha.txt").write_text("first line\nneedle here\n", encoding="utf-8")
        (self.work / "beta.log").write_text("nothing\n", encoding="utf-8")
        sub = self.work / "sub"
        sub.mkdir()
        (sub / "alpha.md").write_text("needle in markdown\n", encoding="utf-8")
        hidden = self.work / ".hidden"
        hidden.mkdir()
        (hidden / "alpha.txt").write_text("needle hidden\n", encoding="utf-8")
        git = self.work / ".git"
        git.mkdir()
        (git / "alpha.txt").write_text("needle git\n", encoding="utf-8")
        listing = files.list_dir(str(self.work), "*.txt")
        self.assertEqual([e["name"] for e in listing["entries"]], ["alpha.txt"])
        self.assertTrue(files.verify_action("file.list", {"path": str(self.work), "pattern": "*.txt"}, listing)["verified"])
        by_name = files.search_files(str(self.work), name="alpha")
        names = sorted(Path(r["path"]).name for r in by_name["results"])
        self.assertEqual(names, ["alpha.md", "alpha.txt"])
        by_text = files.search_files(str(self.work), text="needle")
        paths = sorted(Path(r["path"]).relative_to(self.work).as_posix() for r in by_text["results"])
        self.assertEqual(paths, ["alpha.txt", "sub/alpha.md"])
        self.assertTrue(files.verify_action("file.search", {"root": str(self.work), "text": "needle"}, by_text)["verified"])
        both = files.search_files(str(self.work), name="*.md", text="needle")
        self.assertEqual([Path(r["path"]).name for r in both["results"]], ["alpha.md"])
        with self.assertRaises(files.FileActionError) as err:
            files.search_files(str(self.work))
        self.assertEqual(err.exception.code, "bad_request")


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.manager = TerminalManager()

    def tearDown(self):
        self.manager.stop_all()

    def test_session_keeps_state_and_reports_exit_codes(self):
        started = self.manager.start("work")
        self.assertTrue(started["ok"])
        first = self.manager.run("work", "export JARVIS_TEST_VAR=hello; cd /tmp; echo one", 10)
        self.assertEqual(first["exit_code"], 0)
        self.assertEqual(first["stdout"], "one")
        second = self.manager.run("work", "echo $JARVIS_TEST_VAR; pwd", 10)
        self.assertEqual(second["stdout"].splitlines(), ["hello", "/tmp"])
        bad = self.manager.run("work", "false", 10)
        self.assertEqual(bad["exit_code"], 1)
        self.assertFalse(self.manager.verify(bad, {})["verified"])
        self.assertTrue(self.manager.verify(bad, {"exit_code": 1})["verified"])
        self.assertTrue(self.manager.verify(first, {"stdout_contains": ["one"]})["verified"])
        self.assertFalse(self.manager.verify(first, {"stdout_contains": ["missing"]})["verified"])
        self.assertEqual(len(self.manager.list()["sessions"]), 1)
        read = self.manager.read("work")
        self.assertTrue(read["alive"])
        self.assertEqual(read["last"]["run_id"], bad["run_id"])
        stopped = self.manager.stop("work")
        self.assertTrue(stopped["stopped"])
        self.assertEqual(self.manager.list()["sessions"], [])
        # A run for a stopped or missing session starts a fresh shell on demand.
        again = self.manager.run("work", "echo restarted", 10)
        self.assertEqual(again["stdout"], "restarted")
        self.assertEqual(len(self.manager.list()["sessions"]), 1)

    def test_timeout_stops_the_session_and_bad_names_are_rejected(self):
        self.manager.start("slow")
        with self.assertRaises(TerminalError) as err:
            self.manager.run("slow", "sleep 5", 1)
        self.assertEqual(err.exception.code, "timeout")
        self.assertEqual(self.manager.list()["sessions"], [])
        with self.assertRaises(TerminalError) as err:
            self.manager.start("bad name!")
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(TerminalError) as err:
            self.manager.run("x", "", 5)
        self.assertEqual(err.exception.code, "bad_request")

    def test_global_stop_blocks_runs_and_markers_are_shell_specific(self):
        stopped = TerminalManager(should_stop=lambda: True)
        with self.assertRaises(TerminalError) as err:
            stopped.run("default", "echo hi", 5)
        self.assertEqual(err.exception.code, "stopped")
        self.assertIn("__JARVIS_DONE_abc__", marker_command("bash", "abc"))
        self.assertIn("%ERRORLEVEL%", marker_command("cmd", "abc"))
        self.assertIn("Write-Output", marker_command("powershell", "abc"))
        self.manager.start("a")
        self.manager.start("b")
        self.assertEqual(self.manager.stop_all(), 2)
        self.assertEqual(self.manager.list()["sessions"], [])


class OfficeTests(unittest.TestCase):
    def test_valid_requests_and_scripts_never_embed_user_text(self):
        marker = "UNIQUE_USER_TEXT_9f3"
        word = office.validate_request("word", "create", {"path": "~/doc.docx", "text": marker})
        script = office.build_script(*word)
        self.assertNotIn(marker, script)
        self.assertIn("Word.Application", script)
        self.assertIn("$a.text", script)
        excel = office.validate_request("excel", "create", {"path": "book.xlsx", "rows": [["Name", "Qty"], [marker, 2]]})
        script = office.build_script(*excel)
        self.assertNotIn(marker, script)
        self.assertIn("Excel.Application", script)
        self.assertIn("SaveAs", script)
        ppt = office.validate_request("powerpoint", "create", {"path": "deck.pptx", "title": marker, "bullets": [marker]})
        self.assertNotIn(marker, office.build_script(*ppt))
        self.assertIn("PowerPoint.Application", office.build_script(*ppt))
        draft = office.validate_request("outlook", "draft", {"to": "a@example.com", "subject": marker, "body": marker})
        script = office.build_script(*draft)
        self.assertNotIn(marker, script)
        self.assertIn("$mail.Save()", script)
        self.assertNotIn(".Send(", script)
        self.assertIn("Outlook.Application", script)
        access = office.validate_request("access", "query", {"path": "db.accdb", "sql": "SELECT * FROM T WHERE name = 'x'"})
        self.assertNotIn("SELECT * FROM T", office.build_script(*access))
        self.assertIn("Access.Application", office.build_script(*access))

    def test_outlook_never_sends_and_access_is_select_only(self):
        with self.assertRaises(office.OfficeError) as err:
            office.validate_request("outlook", "send", {"to": "a@example.com"})
        self.assertEqual(err.exception.code, "unknown_action")
        for sql in ("DELETE FROM T", "UPDATE T SET x=1", "SELECT * FROM T; DROP TABLE T", "SELECT * INTO X FROM T", "INSERT INTO T VALUES (1)", "EXEC sp_who"):
            with self.assertRaises(office.OfficeError) as err:
                office.validate_request("access", "query", {"path": "db.accdb", "sql": sql})
            self.assertEqual(err.exception.code, "read_only_query", sql)
        with self.assertRaises(office.OfficeError) as err:
            office.validate_request("word", "create", {"path": "a.docx", "text": "x" * (office.MAX_TEXT + 1)})
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(office.OfficeError) as err:
            office.validate_request("excel", "create", {"path": "a.xlsx", "rows": [["x"] * 51]})
        self.assertEqual(err.exception.code, "too_large")
        with self.assertRaises(office.OfficeError) as err:
            office.validate_request("word", "create", {"path": "a.docx", "text": "bad\x00text"})
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(office.OfficeError) as err:
            office.validate_request("unknown", "create", {"path": "a"})
        self.assertEqual(err.exception.code, "unknown_action")

    def test_office_run_is_unavailable_off_windows(self):
        if os.name == "nt":
            self.skipTest("Linux-only check")
        with self.assertRaises(office.OfficeError) as err:
            office.OfficeRunner().run("word", "create", {"path": "a.docx", "text": "hi"})
        self.assertEqual(err.exception.code, "unsupported_platform")


class UiaAndWindowTests(unittest.TestCase):
    def test_uia_output_parsing_and_structured_summary(self):
        sample = {"ok": True, "root": {"role": "Window", "name": "Notepad"}, "nodes": [
            {"role": "ControlType.Window", "name": "Notepad", "depth": 0, "bounds": {"x": 0, "y": 0, "width": 800, "height": 600}, "patterns": []},
            {"role": "Edit", "name": "Text editor", "value": "hello", "focused": True, "depth": 1, "bounds": {"x": 10, "y": 40, "width": 300, "height": 200}, "patterns": ["value"]},
            {"role": "Button", "name": "Save", "depth": 1, "patterns": ["invoke"], "enabled": True},
        ]}
        parsed = uia.parse_output("noise line\n" + json.dumps(sample) + "\n")
        self.assertTrue(parsed["ok"])
        self.assertEqual(uia.clean_role("ControlType.Button"), "Button")
        text = uia.summarize_tree(parsed["nodes"])
        self.assertIn('[Window] "Notepad"', text)
        self.assertIn("[Edit] \"Text editor\" value='hello' focused (value)", text)
        self.assertIn("[Button] \"Save\" (invoke)", text)
        self.assertIn("  [Edit]", text)
        self.assertTrue(uia.summarize_tree(parsed["nodes"], limit=20).endswith("(tree cut)"))
        self.assertEqual([n["name"] for n in uia.filter_nodes(parsed["nodes"], name_contains="save")], ["Save"])
        self.assertEqual([n["name"] for n in uia.filter_nodes(parsed["nodes"], role="ControlType.Edit")], ["Text editor"])
        with self.assertRaises(uia.UiaError):
            uia.parse_output("no json here")
        self.assertIn("UIAutomationClient", uia._UIA_PS)
        self.assertIn("TryGetCurrentPattern", uia._UIA_PS)
        if os.name != "nt":
            with self.assertRaises(uia.UiaError) as err:
                uia.UiaClient().tree(123)
            self.assertEqual(err.exception.code, "unsupported_platform")

    def test_window_filter_and_launch_validation(self):
        rows = [
            {"hwnd": 2, "title": "Beta - Notepad", "pid": 20, "class_name": "Notepad", "rect": {"x": 0, "y": 0, "width": 100, "height": 80}},
            {"hwnd": 1, "title": "Alpha - Notepad", "pid": 10, "class_name": "Notepad", "rect": {"x": 0, "y": 0, "width": 100, "height": 80}},
            {"hwnd": 3, "title": "Calculator", "pid": 30, "class_name": "Calc", "rect": {"x": 0, "y": 0, "width": 100, "height": 80}},
        ]
        filtered = windows.filter_windows(rows, "notepad")
        self.assertEqual([w["title"] for w in filtered], ["Alpha - Notepad", "Beta - Notepad"])
        self.assertEqual(len(windows.filter_windows(rows)), 3)
        self.assertIn("Alpha - Notepad", windows.window_summary(filtered[0]))
        spec = windows.validate_launch(sys.executable, ["-c", "print(1)"])
        self.assertEqual(spec["argv"][1:], ["-c", "print(1)"])
        with self.assertRaises(windows.WindowError) as err:
            windows.validate_launch("/definitely/not/here")
        self.assertEqual(err.exception.code, "not_found")
        with self.assertRaises(windows.WindowError) as err:
            windows.validate_launch(str(Path(tempfile.gettempdir())))
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(windows.WindowError) as err:
            windows.validate_launch(sys.executable, ["bad\x00arg"])
        self.assertEqual(err.exception.code, "bad_request")
        with self.assertRaises(windows.WindowError) as err:
            windows.validate_launch("definitely-not-a-real-app-name-xyz")
        self.assertEqual(err.exception.code, "not_found")


class ImageTests(unittest.TestCase):
    @staticmethod
    def _bmp(width, height, rows, bits=32, top_down=True):
        bpp = bits // 8
        stride = ((width * bpp + 3) // 4) * 4
        body = bytearray()
        for row in rows:
            line = bytearray()
            for (r, g, b) in row:
                line += bytes((b, g, r, 255)) if bpp == 4 else bytes((b, g, r))
            line += b"\x00" * (stride - len(line))
            body += line
        if not top_down:
            body = b"".join(bytes(body[i:i + stride]) for i in range(len(body) - stride, -1, -stride))
        header = b"BM" + struct.pack("<IHHI", 54 + len(body), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, width, -height if top_down else height, 1, bits, 0, len(body), 0, 0, 0, 0)
        return header + bytes(body)

    @staticmethod
    def _decode_png(data: bytes):
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        pos = 8
        chunks = {}
        while pos < len(data):
            length = struct.unpack(">I", data[pos:pos + 4])[0]
            kind = data[pos + 4:pos + 8]
            payload = data[pos + 8:pos + 8 + length]
            chunks.setdefault(kind, []).append(payload)
            pos += 12 + length
        width, height = struct.unpack(">II", chunks[b"IHDR"][0][:8])
        raw = zlib.decompress(b"".join(chunks[b"IDAT"]))
        rows = []
        stride = 1 + width * 3
        for y in range(height):
            line = raw[y * stride:(y + 1) * stride]
            assert line[0] == 0
            rows.append([tuple(line[1 + x * 3:4 + x * 3]) for x in range(width)])
        return width, height, rows

    def test_bmp_to_png_keeps_size_and_pixel_order(self):
        rows = [[(255, 0, 0), (0, 255, 0)], [(0, 0, 255), (10, 20, 30)]]
        for bits in (32, 24):
            for top_down in (True, False):
                png = images.bmp_to_png(self._bmp(2, 2, rows, bits=bits, top_down=top_down))
                width, height, decoded = self._decode_png(png)
                self.assertEqual((width, height), (2, 2))
                self.assertEqual(decoded, rows)
        with self.assertRaises(images.ImageError):
            images.bmp_to_png(b"not a bmp")
        with self.assertRaises(images.ImageError):
            images.bmp_to_png(self._bmp(2, 2, rows)[:60])
        self.assertEqual(images.mime_for_path("shot.PNG"), "image/png")
        self.assertEqual(images.mime_for_path("photo.jpeg"), "image/jpeg")
        with self.assertRaises(images.ImageError):
            images.mime_for_path("file.bmp")


class VisionProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.image = {"mime": "image/png", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")}

    def tearDown(self):
        self.tmp.cleanup()

    def _messages(self):
        return [{"role": "user", "content": "What is in this picture?", "images": [self.image]}]

    def test_openai_compatible_sends_image_url_parts(self):
        transport = FakeTransport()
        service = _provider_service(self.home / "openai", "openai_compatible", "gpt-4o", "https://api.openai.com/v1", transport)
        out = service.chat({"messages": self._messages(), "max_tokens": 50})
        self.assertEqual(out["content"], "I see a test image.")
        body = transport.requests[0]["body"]
        parts = body["messages"][0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "What is in this picture?"})
        self.assertEqual(parts[1]["type"], "image_url")
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertNotIn("images", body["messages"][0])

    def test_anthropic_sends_base64_image_blocks(self):
        transport = FakeTransport({"content": [{"type": "text", "text": "a picture"}], "usage": {"input_tokens": 5, "output_tokens": 2}})
        service = _provider_service(self.home / "anthropic", "anthropic", "claude-sonnet-4-5", "https://api.anthropic.com/v1", transport)
        out = service.chat({"messages": self._messages(), "max_tokens": 50})
        self.assertEqual(out["content"], "a picture")
        body = transport.requests[0]["body"]
        blocks = body["messages"][0]["content"]
        self.assertEqual(blocks[0], {"type": "text", "text": "What is in this picture?"})
        self.assertEqual(blocks[1]["type"], "image")
        self.assertEqual(blocks[1]["source"]["media_type"], "image/png")
        self.assertEqual(blocks[1]["source"]["data"], self.image["data"])

    def test_gemini_sends_inline_data_parts(self):
        transport = FakeTransport({"candidates": [{"content": {"parts": [{"text": "gemini sees it"}]}}], "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 2}})
        service = _provider_service(self.home / "gemini", "gemini", "gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta", transport)
        out = service.chat({"messages": self._messages(), "max_tokens": 50})
        self.assertEqual(out["content"], "gemini sees it")
        parts = transport.requests[0]["body"]["contents"][0]["parts"]
        self.assertEqual(parts[0], {"text": "What is in this picture?"})
        self.assertEqual(parts[1]["inline_data"], {"mime_type": "image/png", "data": self.image["data"]})

    def test_image_requests_need_a_vision_model_and_valid_images(self):
        transport = FakeTransport()
        service = _provider_service(self.home / "text", "openai_compatible", "text-only-model", "https://api.openai.com/v1", transport)
        with self.assertRaises(ProviderError) as err:
            service.chat({"messages": self._messages(), "max_tokens": 50})
        self.assertEqual(err.exception.code, "no_route")
        self.assertEqual(transport.requests, [])
        good = _provider_service(self.home / "good", "openai_compatible", "gpt-4o", "https://api.openai.com/v1", FakeTransport())
        for bad in ([{"mime": "image/bmp", "data": "AAAA"}], [{"mime": "image/png", "data": "not base64!"}], [{"mime": "image/png", "data": "AAAA"}] * 5):
            with self.assertRaises(ProviderError) as err:
                good.chat({"messages": [{"role": "user", "content": "x", "images": bad}]})
            self.assertEqual(err.exception.code, "bad_request")


class ServiceAndSidecarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.work = self.root / "work"
        self.work.mkdir()
        self.old_xdg = os.environ.get("XDG_DATA_HOME")
        os.environ["XDG_DATA_HOME"] = str(self.root / "data")
        self.events = []
        self.disp = Dispatcher(self.home, emit=lambda name, data: self.events.append((name, data)))

    def tearDown(self):
        self.disp.shutdown({})
        if self.old_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self.old_xdg
        self.tmp.cleanup()

    def _set(self, fid, enabled):
        self.disp.dispatch("features.set", {"feature_id": fid, "enabled": enabled})

    def test_switches_gate_new_tools_and_actions(self):
        tools = self.disp.dispatch("tools.list", {})
        for name in ("terminal.run", "file.delete", "file.search", "office.word", "desktop.list_windows", "desktop.uia_tree", "desktop.uia_type", "browser.screenshot"):
            self.assertIn(name, tools["terminal"] + tools["file"] + tools["office"] + tools["desktop"] + tools["browser"])
        self.assertEqual(tools["ai"], ["ai.vision"])
        cases = [
            ("A4", "terminal.list", {}),
            ("A5", "file.read", {"path": str(self.work / "x.txt")}),
            ("A7", "office.word", {"action": "read", "path": str(self.work / "x.docx")}),
            ("A2", "desktop.uia_tree", {}),
            ("A2", "browser.screenshot", {"tab_id": "tab-1"}),
            ("A1", "desktop.uia_type", {"name": "Field", "text": "x"}),
            ("A3", "desktop.list_windows", {}),
        ]
        for fid, method, args in cases:
            self._set(fid, False)
            with self.assertRaises(Exception) as err:
                self.disp.dispatch("automation.execute", {"method": method, "args": args})
            self.assertEqual(getattr(err.exception, "code", ""), "feature_disabled", method)
            self._set(fid, True)
        self._set("A2", False)
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("ai.vision", {"prompt": "what is this", "image_base64": "AAAA", "mime": "image/png"})
        self.assertEqual(getattr(err.exception, "code", ""), "feature_disabled")
        self._set("A2", True)
        self._set("A8", False)
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("automation.stop", {})
        self.assertEqual(getattr(err.exception, "code", ""), "feature_disabled")
        self._set("A8", True)
        # A6 stays usable when only A5 is off.
        self._set("A5", False)
        (self.work / "find.txt").write_text("needle\n", encoding="utf-8")
        found = self.disp.dispatch("automation.execute", {"method": "file.search", "args": {"root": str(self.work), "text": "needle"}})
        self.assertEqual(found["count"], 1)
        self._set("A5", True)
        # Desktop actions are real routes; on Linux the driver reports the platform limit.
        if os.name != "nt":
            with self.assertRaises(Exception) as err:
                self.disp.dispatch("automation.execute", {"method": "desktop.list_windows", "args": {}})
            self.assertEqual(getattr(err.exception, "code", ""), "unsupported_platform")

    def test_terminal_runs_through_sidecar_and_verifies(self):
        args = {"session": "side", "command": "echo sidecar-ok"}
        out = self.disp.dispatch("automation.execute", {"method": "terminal.run", "args": args})
        self.assertEqual(out["exit_code"], 0)
        self.assertEqual(out["stdout"], "sidecar-ok")
        verified = self.disp.dispatch("automation.verify", {"method": "terminal", "args": {"method": "terminal.run", "call_args": args, "expect": {}, "evidence": out}})
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["state"], "verified")
        failed = self.disp.dispatch("automation.execute", {"method": "terminal.run", "args": {"session": "side", "command": "false"}})
        check = self.disp.dispatch("automation.verify", {"method": "terminal", "args": {"method": "terminal.run", "call_args": {}, "expect": {}, "evidence": failed}})
        self.assertFalse(check["verified"])
        stopped = self.disp.dispatch("automation.execute", {"method": "terminal.stop", "args": {"session": "side"}})
        self.assertTrue(stopped["stopped"])

    def test_file_actions_run_through_sidecar_and_verify(self):
        p = self.work / "side.txt"
        w = self.disp.dispatch("automation.execute", {"method": "file.write", "args": {"path": str(p), "content": "a\nb\n"}})
        v = self.disp.dispatch("automation.verify", {"method": "file", "args": {"method": "file.write", "call_args": {"path": str(p), "content": "a\nb\n"}, "expect": {}, "evidence": w}})
        self.assertTrue(v["verified"])
        e = self.disp.dispatch("automation.execute", {"method": "file.edit", "args": {"path": str(p), "start_line": 2, "end_line": 2, "content": "B"}})
        self.assertEqual(p.read_text(encoding="utf-8"), "a\nB\n")
        self.assertTrue(self.disp.dispatch("automation.verify", {"method": "file", "args": {"method": "file.edit", "call_args": {"path": str(p), "start_line": 2, "end_line": 2, "content": "B"}, "expect": {}, "evidence": e}})["verified"])
        d = self.disp.dispatch("automation.execute", {"method": "file.delete", "args": {"path": str(p)}})
        self.assertTrue(d["recycled"])
        self.assertTrue(self.disp.dispatch("automation.verify", {"method": "file", "args": {"method": "file.delete", "call_args": {"path": str(p)}, "expect": {}, "evidence": d}})["verified"])
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("automation.execute", {"method": "file.read", "args": {"path": str(p)}})
        self.assertEqual(getattr(err.exception, "code", ""), "not_found")

    def test_global_stop_halts_actions_and_terminals_until_resume(self):
        self.disp.dispatch("automation.execute", {"method": "terminal.start", "args": {"session": "stopme"}})
        status = self.disp.dispatch("automation.stop", {})
        self.assertTrue(status["stopped"])
        self.assertEqual(status["terminal_sessions"], 0)
        self.assertIn("automation.stopped", [name for name, _ in self.events])
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("automation.execute", {"method": "file.list", "args": {"path": str(self.work)}})
        self.assertEqual(getattr(err.exception, "code", ""), "stopped")
        with self.assertRaises(Exception) as err:
            self.disp.dispatch("automation.execute", {"method": "terminal.run", "args": {"command": "echo hi"}})
        self.assertEqual(getattr(err.exception, "code", ""), "stopped")
        self.assertTrue(self.disp.dispatch("automation.status", {})["stopped"])
        resumed = self.disp.dispatch("automation.resume", {})
        self.assertFalse(resumed["stopped"])
        self.assertIn("automation.resumed", [name for name, _ in self.events])
        listed = self.disp.dispatch("automation.execute", {"method": "file.list", "args": {"path": str(self.work)}})
        self.assertTrue(listed["ok"])

    def test_ai_vision_route_sends_image_and_returns_answer(self):
        transport = FakeTransport()
        disp = Dispatcher(self.home / "vision", transport=transport)
        try:
            disp.dispatch("providers.configure", {"provider_id": "openai", "patch": {"models": ["gpt-4o"], "base_url": "https://api.openai.com/v1"}})
            disp.dispatch("providers.add_key", {"provider_id": "openai", "key": "sk-test-123456"})
            self.assertTrue(disp._vision_available())
            image = self.root / "shot.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            out = disp.dispatch("ai.vision", {"prompt": "What is this?", "image_path": str(image)})
            self.assertTrue(out["ok"])
            self.assertEqual(out["content"], "I see a test image.")
            self.assertEqual(out["image_mime"], "image/png")
            self.assertEqual(out["image_bytes"], len(image.read_bytes()))
            body = transport.requests[0]["body"]
            self.assertEqual(body["messages"][0]["content"][1]["type"], "image_url")
            # Base64 input works too.
            out2 = disp.dispatch("ai.vision", {"prompt": "Again", "image_base64": base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii"), "mime": "image/png"})
            self.assertEqual(out2["content"], "I see a test image.")
            with self.assertRaises(Exception) as err:
                disp.dispatch("ai.vision", {"prompt": "Missing", "image_path": str(self.root / "nope.png")})
            self.assertEqual(getattr(err.exception, "code", ""), "not_found")
            with self.assertRaises(Exception) as err:
                disp.dispatch("ai.vision", {"prompt": "Bad", "image_base64": "!!!", "mime": "image/png"})
            self.assertEqual(getattr(err.exception, "code", ""), "bad_request")
            if os.name != "nt":
                with self.assertRaises(Exception) as err:
                    disp.dispatch("ai.vision", {"prompt": "Screen", "capture": True})
                self.assertEqual(getattr(err.exception, "code", ""), "unsupported_platform")
        finally:
            disp.shutdown({})

    def test_target_plan_uses_vision_only_when_a_vision_model_is_ready(self):
        class FakeBrowser:
            def execute(self, op):
                return {"url": "https://example.org/", "title": "Example", "dom": None, "network": [], "challenge": None}

        service = AutomationService(self.home, features=lambda _fid: True, vision_lookup=lambda: True)
        service.browser = lambda *a, **k: FakeBrowser()  # type: ignore[assignment]
        out = service.execute("browser.target_plan", {"tab_id": "tab-1", "name": "Go"})
        vision = [s for s in out["order"] if s["step"] == "vision"]
        self.assertEqual(len(vision), 1)
        self.assertEqual(vision[0]["method"], "ai.vision")
        service.vision_lookup = lambda: False
        out2 = service.execute("browser.target_plan", {"tab_id": "tab-1", "name": "Go"})
        skipped = {s["step"]: s["reason"] for s in out2["skipped"]}
        self.assertIn("Vision is off", skipped["vision"])


if __name__ == "__main__":
    unittest.main()
