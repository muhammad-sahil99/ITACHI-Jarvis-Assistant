"""E6 local authenticated HTTP API on 127.0.0.1.

Every request needs `Authorization: Bearer <token>`. The token comes from
JARVIS_API_TOKEN (at least 16 characters) or is generated on start and
written to `<home>/api_token` with owner-only permissions. The server binds
only to the loopback address.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

MAX_BODY_BYTES = 1_000_000
STATUS_BY_CODE = {
    "unauthorized": 401, "bad_request": 400, "bad_json": 400, "not_found": 404, "too_large": 413,
    "feature_disabled": 403, "stopped": 409, "exists": 409, "no_provider": 503, "no_route": 503,
    "rate_limit": 429, "timeout": 504, "network": 502, "mcp_timeout": 504,
}


class LocalApiError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class LocalApiServer:
    def __init__(self, home: Path | str, routes: dict[tuple[str, str], Callable[[dict[str, Any]], Any]], port: int = 0, token: str | None = None):
        self.home = Path(home)
        self.routes = routes
        env_token = str(token if token is not None else (os.environ.get("JARVIS_API_TOKEN") or "")).strip()
        self.token_path: Path | None = None
        if env_token:
            if len(env_token) < 16 or any(ch.isspace() for ch in env_token):
                raise LocalApiError("bad_request", "JARVIS_API_TOKEN must be at least 16 characters without spaces.")
            self.token = env_token
        else:
            self.token = secrets.token_urlsafe(32)
            self.home.mkdir(parents=True, exist_ok=True)
            path = self.home / "api_token"
            path.write_text(self.token + "\n", encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self.token_path = path
        try:
            self.port = int(port)
        except (TypeError, ValueError) as exc:
            raise LocalApiError("bad_request", "port must be an integer.") from exc
        if not 0 <= self.port <= 65535:
            raise LocalApiError("bad_request", "port must be between 0 and 65535.")
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> dict[str, Any]:
        if self._server is not None:
            return self.status()
        api = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "JarvisLocal/0.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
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

            def _handle(self, method: str) -> None:
                auth = self.headers.get("Authorization") or ""
                supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not supplied or not hmac.compare_digest(supplied, api.token):
                    self._send(401, {"ok": False, "error": {"code": "unauthorized", "message": "Send Authorization: Bearer <token> from the api_token file."}})
                    return
                path = self.path.split("?", 1)[0].rstrip("/") or "/"
                handler = api.routes.get((method, path))
                if handler is None:
                    self._send(404, {"ok": False, "error": {"code": "not_found", "message": "No such endpoint."}})
                    return
                params: dict[str, Any] = {}
                if method == "POST":
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = 0
                    if length < 0 or length > MAX_BODY_BYTES:
                        self._send(413, {"ok": False, "error": {"code": "too_large", "message": "The request body is too large."}})
                        return
                    raw = self.rfile.read(length) if length else b""
                    if raw:
                        try:
                            value = json.loads(raw.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            self._send(400, {"ok": False, "error": {"code": "bad_json", "message": "The request body is not valid JSON."}})
                            return
                        if not isinstance(value, dict):
                            self._send(400, {"ok": False, "error": {"code": "bad_request", "message": "The request body must be a JSON object."}})
                            return
                        params = value
                try:
                    result = handler(params)
                    self._send(200, result if isinstance(result, dict) else {"ok": True, "result": result})
                except Exception as exc:  # mapped below, never leaks a traceback
                    code = str(getattr(exc, "code", "") or "")
                    message = str(getattr(exc, "message", "") or "")
                    if code:
                        status = STATUS_BY_CODE.get(code, 400)
                        self._send(status, {"ok": False, "error": {"code": code, "message": message[:300] or "The request failed."}})
                    else:
                        self._send(500, {"ok": False, "error": {"code": "internal", "message": f"The request failed: {type(exc).__name__}"}})

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        try:
            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        except OSError as exc:
            raise LocalApiError("port_in_use", f"The local API could not bind 127.0.0.1:{self.port}: {type(exc).__name__}") from exc
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, name="jarvis-local-api", daemon=True)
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
        if thread is not None:
            thread.join(timeout=2.0)
        return self.status()

    def status(self) -> dict[str, Any]:
        return {
            "ok": True, "running": self._server is not None, "host": "127.0.0.1",
            "port": self.port if self._server is not None else 0,
            "token_path": str(self.token_path) if self.token_path else "",
        }
