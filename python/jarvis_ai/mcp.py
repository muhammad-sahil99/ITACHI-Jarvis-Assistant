"""E6 MCP: a stdio client for configured MCP servers and a small stdio server.

Client: reads `<home>/mcp.json` server entries and speaks JSON-RPC 2.0 over
newline-delimited stdio (initialize, tools/list, tools/call).
Server: `python -m jarvis_ai.mcp --serve --home <home>` exposes read-only
JARVIS stores (skills, fixes, plugins) to an MCP client.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, TextIO

from .config import jarvis_home
from .features import FeatureStore
from .fixes_store import FixError, find_fixes, load_fixes
from .plugins import PluginActionError, list_plugins
from .skills_store import SkillError, get_skill, load_skills

PROTOCOL_VERSION = "2024-11-05"
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")
MAX_SERVERS = 20


class McpError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------- configuration ----------
def servers_path(home: Path | str) -> Path:
    return Path(home) / "mcp.json"


def validate_servers(servers: Any) -> list[dict[str, Any]]:
    if not isinstance(servers, list) or len(servers) > MAX_SERVERS:
        raise McpError("bad_request", f"servers must be a list of up to {MAX_SERVERS} entries.")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in servers:
        if not isinstance(item, dict):
            raise McpError("bad_request", "Every server must be an object with name, command and args.")
        name = str(item.get("name") or "").strip().lower()
        if not NAME_RE.match(name):
            raise McpError("bad_request", "Server names use lowercase letters, numbers, dash and underscore, up to 40 characters.")
        if name in seen:
            raise McpError("bad_request", f"Duplicate MCP server name: {name}")
        command = item.get("command")
        if not isinstance(command, str) or not command.strip() or len(command) > 1000 or "\x00" in command:
            raise McpError("bad_request", f"Server '{name}' needs a command.")
        args = item.get("args") or []
        if not isinstance(args, list) or len(args) > 30 or any(not isinstance(a, str) or len(a) > 1000 or "\x00" in a for a in args):
            raise McpError("bad_request", f"Server '{name}' args must be up to 30 text items.")
        env = item.get("env") or {}
        if not isinstance(env, dict) or len(env) > 30:
            raise McpError("bad_request", f"Server '{name}' env must be a small key/value object.")
        clean_env: dict[str, str] = {}
        for key, value in env.items():
            if not isinstance(key, str) or not ENV_KEY_RE.match(key) or not isinstance(value, str) or len(value) > 4000 or "\x00" in value:
                raise McpError("bad_request", f"Server '{name}' env keys and values must be text.")
            clean_env[key] = value
        seen.add(name)
        out.append({"name": name, "command": command.strip(), "args": list(args), "env": clean_env})
    return out


def load_servers(home: Path | str) -> list[dict[str, Any]]:
    path = servers_path(home)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpError("bad_file", "mcp.json could not be read.") from exc
    items = raw.get("servers") if isinstance(raw, dict) else raw
    try:
        return validate_servers(items or [])
    except McpError as exc:
        raise McpError("bad_file", "mcp.json is not valid: " + exc.message) from exc


def save_servers(home: Path | str, servers: list[dict[str, Any]]) -> None:
    path = servers_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="mcp-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "servers": servers}, handle, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ---------- client ----------
class McpStdioClient:
    def __init__(self, name: str, command: str, args: list[str] | None = None, env: dict[str, str] | None = None, timeout: float = 20.0):
        self.name = name
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.timeout = float(timeout)
        self.proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: collections.deque[str] = collections.deque(maxlen=50)
        self._id = 0
        self.protocol_version = ""
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}

    def start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        env = dict(os.environ)
        env.update(self.env)
        try:
            self.proc = subprocess.Popen(
                [self.command, *self.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
            )
        except OSError as exc:
            raise McpError("mcp_start_failed", f"MCP server '{self.name}' could not start: {type(exc).__name__}") from exc
        threading.Thread(target=self._read_stdout, name=f"mcp-out-{self.name}", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"mcp-err-{self.name}", daemon=True).start()

    def _read_stdout(self) -> None:
        proc = self.proc
        try:
            if proc and proc.stdout:
                for line in proc.stdout:
                    self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)

    def _read_stderr(self) -> None:
        proc = self.proc
        try:
            if proc and proc.stderr:
                for line in proc.stderr:
                    self._stderr.append(line.rstrip()[:300])
        except (OSError, ValueError):
            pass

    def _send(self, payload: dict[str, Any]) -> None:
        if self.proc is None or self.proc.poll() is not None or self.proc.stdin is None:
            raise McpError("mcp_closed", f"MCP server '{self.name}' is not running.")
        try:
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise McpError("mcp_closed", f"MCP server '{self.name}' closed the connection.") from exc

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        self.start()
        self._id += 1
        request_id = self._id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("mcp_timeout", f"MCP server '{self.name}' did not answer {method} in time.")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty as exc:
                raise McpError("mcp_timeout", f"MCP server '{self.name}' did not answer {method} in time.") from exc
            if line is None:
                raise McpError("mcp_closed", f"MCP server '{self.name}' closed the connection.")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue
            error = message.get("error")
            if isinstance(error, dict):
                raise McpError("mcp_error", str(error.get("message") or "MCP server returned an error.")[:300])
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.start()
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self) -> dict[str, Any]:
        if self.protocol_version:
            return {"protocol_version": self.protocol_version, "server_info": self.server_info, "capabilities": self.capabilities}
        result = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "JARVIS", "version": "0.1.0"},
        })
        self.protocol_version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        self.server_info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
        self.capabilities = result.get("capabilities") if isinstance(result.get("capabilities"), dict) else {}
        self.notify("notifications/initialized", {})
        return {"protocol_version": self.protocol_version, "server_info": self.server_info, "capabilities": self.capabilities}

    def tools(self) -> list[dict[str, Any]]:
        self.initialize()
        found: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(10):
            result = self.request("tools/list", {"cursor": cursor} if cursor else {})
            for tool in result.get("tools") or []:
                if not isinstance(tool, dict) or not tool.get("name"):
                    continue
                annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
                found.append({
                    "name": str(tool["name"]), "description": str(tool.get("description") or "")[:500],
                    "input_schema": tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {},
                    "read_only": bool(annotations.get("readOnlyHint")),
                })
            cursor = str(result.get("nextCursor") or "") or None
            if not cursor:
                break
        return found

    def call_tool(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        self.initialize()
        result = self.request("tools/call", {"name": str(tool), "arguments": arguments if isinstance(arguments, dict) else {}})
        texts: list[str] = []
        for part in result.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
        return {
            "ok": not bool(result.get("isError")), "content": "\n".join(texts)[:20000],
            "structured": result.get("structuredContent"), "is_error": bool(result.get("isError")),
        }

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except (OSError, ValueError):
                pass


class McpManager:
    def __init__(self, home: Path | str):
        self.home = Path(home)
        self._clients: dict[str, McpStdioClient] = {}

    def servers(self) -> list[dict[str, Any]]:
        out = []
        for server in load_servers(self.home):
            client = self._clients.get(server["name"])
            out.append({**server, "connected": bool(client and client.proc and client.proc.poll() is None)})
        return out

    def configure(self, servers: Any) -> list[dict[str, Any]]:
        clean = validate_servers(servers)
        save_servers(self.home, clean)
        self.close()
        return self.servers()

    def _client(self, name: Any) -> McpStdioClient:
        wanted = str(name or "").strip().lower()
        server = next((s for s in load_servers(self.home) if s["name"] == wanted), None)
        if server is None:
            raise McpError("mcp_not_configured", f"No MCP server named '{wanted}' is configured.")
        if wanted not in self._clients:
            self._clients[wanted] = McpStdioClient(server["name"], server["command"], server.get("args"), server.get("env"))
        return self._clients[wanted]

    def tools(self, server: Any) -> list[dict[str, Any]]:
        return self._client(server).tools()

    def call(self, server: Any, tool: Any, arguments: Any = None) -> dict[str, Any]:
        if not isinstance(tool, str) or not tool.strip():
            raise McpError("bad_request", "A tool name is required.")
        if arguments is not None and not isinstance(arguments, dict):
            raise McpError("bad_request", "arguments must be an object.")
        return self._client(server).call_tool(tool.strip(), arguments)

    def disconnect(self, server: Any = None) -> list[dict[str, Any]]:
        if server in (None, ""):
            self.close()
        else:
            wanted = str(server).strip().lower()
            client = self._clients.pop(wanted, None)
            if client is not None:
                client.close()
        return self.servers()

    def close(self) -> None:
        for client in list(self._clients.values()):
            try:
                client.close()
            except Exception:
                pass
        self._clients.clear()


# ---------- local stdio server ----------
def _tool_specs(home: Path | str) -> list[dict[str, Any]]:
    features = FeatureStore(home).load()
    tools: list[dict[str, Any]] = []
    if features.get("E2"):
        tools.append({"name": "jarvis.skills.list", "description": "List saved JARVIS skills.", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}})
        tools.append({"name": "jarvis.skills.get", "description": "Read one saved skill by name or id.", "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}, "annotations": {"readOnlyHint": True}})
    if features.get("E4"):
        tools.append({"name": "jarvis.fixes.list", "description": "List stored fix knowledge by method and target.", "inputSchema": {"type": "object", "properties": {"method": {"type": "string"}, "target": {"type": "string"}}}, "annotations": {"readOnlyHint": True}})
    if features.get("E5"):
        tools.append({"name": "jarvis.plugins.list", "description": "List authored and installed plugins.", "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}})
    return tools


def handle_request(home: Path | str, request: Any) -> dict[str, Any] | None:
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        request_id = request.get("id") if isinstance(request, dict) else None
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid JSON-RPC request."}}
    method = request.get("method")
    request_id = request.get("id")
    is_notification = "id" not in request
    params = request.get("params") if isinstance(request.get("params"), dict) else {}

    def ok(result: dict[str, Any]) -> dict[str, Any] | None:
        return None if is_notification else {"jsonrpc": "2.0", "id": request_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any] | None:
        return None if is_notification else {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok({"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}}, "serverInfo": {"name": "jarvis", "version": "0.1.0"}})
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": _tool_specs(home)})
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        specs = {t["name"] for t in _tool_specs(home)}
        if name not in specs:
            payload = {"ok": False, "error": {"code": "unknown_tool", "message": f"Unknown tool: {name}"}}
            return ok({"content": [{"type": "text", "text": json.dumps(payload)}], "isError": True})
        try:
            if name == "jarvis.skills.list":
                payload = {"ok": True, "skills": [
                    {"id": s.get("id"), "name": s.get("name"), "site": s.get("site", ""), "source": s.get("source", ""), "steps": len(s.get("steps") or [])}
                    for s in load_skills(home)
                ]}
            elif name == "jarvis.skills.get":
                item = get_skill(home, args.get("name"))
                if item is None:
                    raise McpError("not_found", "Skill not found.")
                payload = {"ok": True, "skill": item}
            elif name == "jarvis.fixes.list":
                payload = {"ok": True, "fixes": find_fixes(home, args["method"], args.get("target")) if args.get("method") else load_fixes(home)}
            elif name == "jarvis.plugins.list":
                payload = list_plugins(home)
            else:
                payload = {"ok": False, "error": {"code": "unknown_tool", "message": "Unknown tool."}}
            text = json.dumps(payload, ensure_ascii=False, default=str)[:200000]
            return ok({"content": [{"type": "text", "text": text}], "isError": False})
        except (SkillError, FixError, PluginActionError, McpError) as exc:
            payload = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
            return ok({"content": [{"type": "text", "text": json.dumps(payload)}], "isError": True})
    return err(-32601, f"Method not found: {method}")


def serve(home: Path | str, inp: TextIO | None = None, out: TextIO | None = None) -> None:
    source = inp or sys.stdin
    sink = out or sys.stdout
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            response: dict[str, Any] | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error."}}
        else:
            response = handle_request(home, request)
        if response is not None:
            sink.write(json.dumps(response, ensure_ascii=False) + "\n")
            sink.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis MCP stdio server")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--home", default=None)
    args = parser.parse_args(argv)
    if not args.serve:
        parser.print_usage(sys.stderr)
        return 2
    serve(Path(args.home) if args.home else jarvis_home())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
