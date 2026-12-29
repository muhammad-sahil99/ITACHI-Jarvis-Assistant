"""K10: phone companion. A small token-protected HTTP page that a phone can open
on the same network. It shows companion status and takes short notes for the
desktop, which hands them to Chef. It is off until the user starts it and asks
for LAN exposure explicitly. Traffic is plain HTTP; use it on a trusted network."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_PORT = 8765
MAX_BODY = 8000

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>JARVIS companion</title>
<style>body{font-family:system-ui,sans-serif;background:#0b1320;color:#e6f1ff;margin:0;padding:20px}
h1{font-size:20px;color:#38e8ff}input,textarea,button{width:100%;box-sizing:border-box;padding:12px;margin:8px 0;border-radius:8px;border:1px solid #2a3b55;background:#121d2e;color:#e6f1ff;font-size:16px}
button{background:#1f8fff;border:0;font-weight:600}small{color:#8aa0bb}</style></head>
<body><h1>JARVIS companion</h1>
<small>Enter the pairing code shown on the desktop. It stays in this browser only.</small>
<input id="code" type="password" placeholder="Pairing code" autocomplete="off">
<button onclick="save()">Connect</button>
<div id="status"></div>
<textarea id="note" rows="3" placeholder="Short note for JARVIS"></textarea>
<button onclick="send()">Send note</button>
<div id="out"></div>
<script>
function code(){return document.getElementById('code').value.trim();}
function save(){localStorage.setItem('jarvis_code',code());load();}
async function api(path,opts){opts=opts||{};opts.headers=Object.assign({'Authorization':'Bearer '+(localStorage.getItem('jarvis_code')||'')},opts.headers||{});
const r=await fetch(path,opts);return r.json();}
async function load(){const s=await api('/api/status');document.getElementById('status').textContent=s.ok?('Connected. Notes waiting: '+s.pending_notes):'Not connected: '+(s.error?s.error.message:'check the code');}
async function send(){const n=document.getElementById('note').value.trim();if(!n)return;const r=await api('/api/note',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:n})});
document.getElementById('out').textContent=r.ok?'Note sent to the desktop.':'Not sent: '+(r.error?r.error.message:'');if(r.ok){document.getElementById('note').value='';load();}}
if(localStorage.getItem('jarvis_code')){document.getElementById('code').value=localStorage.getItem('jarvis_code');load();}
</script></body></html>"""


class PhoneError(ValueError):
    """The phone companion input is not valid."""


def lan_address() -> str:
    """Best-effort local IPv4 address for the LAN URL. Returns '' when unknown."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            address = sock.getsockname()[0]
        finally:
            sock.close()
        if not address or address.startswith("127."):
            return ""
        return address
    except OSError:
        return ""


class PhoneCompanion:
    VERSION = 1

    def __init__(self, home: Path | str, clock: Any = time.time):
        self.home = Path(home)
        self.path = self.home / "companion.json"
        self.clock = clock
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._host = ""
        self._port = 0
        self._expose_lan = False
        self._lock = threading.Lock()

    # ---------- storage ----------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": self.VERSION, "token": "", "notes": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PhoneError("companion.json could not be read as JSON.") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("notes", []), list):
            raise PhoneError("companion.json is damaged.")
        return {"version": self.VERSION, "token": str(raw.get("token") or ""), "notes": [n for n in raw.get("notes", []) if isinstance(n, dict)]}

    def _save(self, data: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        data["notes"] = data["notes"][-100:]
        fd, tmp = tempfile.mkstemp(prefix="companion-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, **data}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def pairing_code(self) -> str:
        with self._lock:
            data = self._load()
            if len(data["token"]) < 16:
                data["token"] = secrets.token_urlsafe(18)
                self._save(data)
            return data["token"]

    def _add_note(self, text: Any) -> dict[str, Any]:
        clean = " ".join(str(text or "").split())
        if not clean or len(clean) > 1000:
            raise PhoneError("A note must be text of 1 to 1000 characters.")
        with self._lock:
            data = self._load()
            note = {"id": uuid.uuid4().hex[:12], "text": clean, "created_at": self.clock(), "delivered": False}
            data["notes"].append(note)
            self._save(data)
            pending = sum(1 for n in data["notes"] if not n.get("delivered"))
            return {"ok": True, "note": note, "pending_notes": pending}

    # ---------- server ----------
    def start(self, port: Any = DEFAULT_PORT, expose_lan: Any = False) -> dict[str, Any]:
        if not isinstance(expose_lan, bool):
            raise PhoneError("expose_lan must be true or false.")
        try:
            port_num = int(DEFAULT_PORT if port is None else port)
        except (TypeError, ValueError) as exc:
            raise PhoneError("port must be a whole number from 1024 to 65535.") from exc
        if not 1024 <= port_num <= 65535:
            raise PhoneError("port must be a whole number from 1024 to 65535.")
        if self._server is not None:
            return self.status()
        token = self.pairing_code()
        companion = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "JarvisPhone/0.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, OSError):
                    pass

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                return bool(supplied) and hmac.compare_digest(supplied, token)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path == "/":
                    body = _PAGE.encode("utf-8")
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Cache-Control", "no-store")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Referrer-Policy", "no-referrer")
                        self.end_headers()
                        self.wfile.write(body)
                    except (BrokenPipeError, OSError):
                        pass
                    return
                if path == "/api/status":
                    if not self._authorized():
                        self._json(401, {"ok": False, "error": {"code": "unauthorized", "message": "Wrong or missing pairing code."}})
                        return
                    try:
                        notes = companion.inbox()["notes"]
                        self._json(200, {"ok": True, "name": "JARVIS companion", "pending_notes": len(notes)})
                    except Exception as exc:
                        self._json(500, {"ok": False, "error": {"code": "internal", "message": type(exc).__name__}})
                    return
                self._json(404, {"ok": False, "error": {"code": "not_found", "message": "No such endpoint."}})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                if path != "/api/note":
                    self._json(404, {"ok": False, "error": {"code": "not_found", "message": "No such endpoint."}})
                    return
                if not self._authorized():
                    self._json(401, {"ok": False, "error": {"code": "unauthorized", "message": "Wrong or missing pairing code."}})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length < 0 or length > MAX_BODY:
                    self._json(413, {"ok": False, "error": {"code": "too_large", "message": "The note is too large."}})
                    return
                raw = self.rfile.read(length) if length else b""
                try:
                    value = json.loads(raw.decode("utf-8")) if raw else {}
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"ok": False, "error": {"code": "bad_json", "message": "The body is not valid JSON."}})
                    return
                if not isinstance(value, dict):
                    self._json(400, {"ok": False, "error": {"code": "bad_request", "message": "The body must be a JSON object."}})
                    return
                try:
                    self._json(200, companion._add_note(value.get("text")))
                except PhoneError as exc:
                    self._json(400, {"ok": False, "error": {"code": "bad_request", "message": str(exc)}})

        host = "0.0.0.0" if expose_lan else "127.0.0.1"
        try:
            server = ThreadingHTTPServer((host, port_num), Handler)
        except OSError as exc:
            raise PhoneError(f"The companion server could not bind {host}:{port_num}: {type(exc).__name__}") from exc
        self._server = server
        self._host = host
        self._port = int(server.server_address[1])
        self._expose_lan = expose_lan
        self._thread = threading.Thread(target=server.serve_forever, name="jarvis-phone", daemon=True)
        self._thread.start()
        return self.status()

    def stop(self) -> dict[str, Any]:
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        return self.status()

    def status(self) -> dict[str, Any]:
        running = self._server is not None
        lan = lan_address()
        return {
            "ok": True, "running": running, "host": self._host if running else "", "port": self._port if running else 0,
            "expose_lan": self._expose_lan if running else False,
            "url": f"http://127.0.0.1:{self._port}/" if running else "",
            "lan_url": f"http://{lan}:{self._port}/" if running and self._expose_lan and lan else "",
            "pairing_code": self.pairing_code(),
            "warning": "Plain HTTP on your local network. Use only on a trusted network." if running and self._expose_lan else "",
        }

    # ---------- desktop side ----------
    def inbox(self) -> dict[str, Any]:
        with self._lock:
            data = self._load()
        notes = sorted([n for n in data["notes"] if not n.get("delivered")], key=lambda n: float(n.get("created_at") or 0))
        return {"ok": True, "notes": notes, "count": len(notes)}

    def ack(self, ids: Any) -> dict[str, Any]:
        if not isinstance(ids, list) or len(ids) > 100:
            raise PhoneError("ids must be a list of up to 100 note ids.")
        wanted = {str(i) for i in ids}
        with self._lock:
            data = self._load()
            marked = 0
            for note in data["notes"]:
                if note.get("id") in wanted and not note.get("delivered"):
                    note["delivered"] = True
                    marked += 1
            if marked:
                self._save(data)
        pending = len(self.inbox()["notes"])
        return {"ok": True, "marked": marked, "pending": pending}
