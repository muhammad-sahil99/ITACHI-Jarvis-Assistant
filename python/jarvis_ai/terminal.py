"""A4 persistent terminal sessions.

Each named session keeps one shell process alive, so cwd, environment
variables and shell state carry from one command to the next. A marker
line printed after each command gives the exit code and splits output.
Commands are real local commands; the C# harness asks for approval first.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

MAX_OUTPUT_CHARS = 64_000
MAX_COMMAND_CHARS = 4000
MAX_SESSIONS = 8
MAX_RUN_RECORDS = 100
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


class TerminalError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def session_name(raw: Any) -> str:
    name = str(raw or "default").strip() or "default"
    if not _NAME_RE.match(name):
        raise TerminalError("bad_request", "Session names use letters, numbers, dash and underscore, up to 40 characters.")
    return name


def marker_command(kind: str, nonce: str) -> str:
    """Command line that prints the exit marker for the chosen shell kind."""
    token = f"__JARVIS_DONE_{nonce}__"
    if kind == "cmd":
        return f"echo {token} %ERRORLEVEL%"
    if kind == "powershell":
        return f'$__jarvis_ok = $?; if ($LASTEXITCODE -ne $null) {{ $__jarvis_code = $LASTEXITCODE }} elseif ($__jarvis_ok) {{ $__jarvis_code = 0 }} else {{ $__jarvis_code = 1 }}; Write-Output "{token} $__jarvis_code"'
    return f"printf '%s %s\\n' '{token}' \"$?\""


class _Session:
    def __init__(self, name: str, kind: str, cwd: str | None):
        self.name = name
        self.kind = kind
        self.proc = subprocess.Popen(
            self._argv(kind), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=cwd, env=self._env(kind),
        )
        self.buffer = ""
        self.eof = False
        self.last: dict[str, Any] | None = None
        self.started_at = time.time()
        self.cond = threading.Condition()
        self.reader = threading.Thread(target=self._read_loop, name=f"jarvis-term-{name}", daemon=True)
        self.reader.start()

    @staticmethod
    def _argv(kind: str) -> list[str]:
        if kind == "cmd":
            return ["cmd.exe", "/Q", "/D"]
        if kind == "powershell":
            return ["powershell.exe", "-NoLogo", "-NoProfile", "-NoExit", "-Command", "-"]
        return ["bash", "--noprofile", "--norc"]

    @staticmethod
    def _env(kind: str) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        if kind == "bash":
            env["PS1"] = ""
            env["PROMPT_COMMAND"] = ""
        return env

    def _read_loop(self) -> None:
        try:
            assert self.proc.stdout is not None
            for chunk in iter(self.proc.stdout.readline, ""):
                with self.cond:
                    self.buffer += chunk
                    if len(self.buffer) > MAX_OUTPUT_CHARS * 4:
                        self.buffer = self.buffer[-MAX_OUTPUT_CHARS * 2:]
                    self.cond.notify_all()
        except (ValueError, OSError):
            pass
        finally:
            with self.cond:
                self.eof = True
                self.cond.notify_all()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, text: str) -> None:
        if not self.alive() or self.proc.stdin is None:
            raise TerminalError("session_closed", f"The terminal session '{self.name}' has ended. Start it again.")
        try:
            self.proc.stdin.write(text)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise TerminalError("session_closed", f"The terminal session '{self.name}' has ended. Start it again.") from exc

    def kill(self) -> None:
        try:
            if self.alive():
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            for pipe in (self.proc.stdin, self.proc.stdout):
                try:
                    if pipe is not None:
                        pipe.close()
                except (OSError, ValueError):
                    pass


class TerminalManager:
    def __init__(self, should_stop: Callable[[], bool] | None = None, emit: Callable[[str, Any], None] | None = None):
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self._runs: deque[dict[str, Any]] = deque(maxlen=MAX_RUN_RECORDS)
        self._should_stop = should_stop or (lambda: False)
        self._emit = emit or (lambda _n, _d: None)

    def _check_stop(self) -> None:
        if self._should_stop():
            raise TerminalError("stopped", "JARVIS was stopped by the user.")

    def _shell_kind(self, shell: Any) -> str:
        kind = str(shell or "").strip().lower()
        if not kind:
            if os.name == "nt":
                return "cmd"
            return "bash"
        if os.name == "nt":
            if kind in ("cmd", "powershell"):
                return kind
        elif kind in ("bash", "sh"):
            return "bash"
        raise TerminalError("bad_request", "That shell is not supported on this system.")

    def start(self, session: Any = "default", cwd: Any = None, shell: Any = None) -> dict[str, Any]:
        self._check_stop()
        name = session_name(session)
        start_dir = None
        if cwd not in (None, ""):
            candidate = Path(str(cwd)).expanduser()
            if not candidate.is_dir():
                raise TerminalError("not_found", "The start folder does not exist.")
            start_dir = str(candidate.resolve())
        with self._lock:
            existing = self._sessions.get(name)
            if existing is not None and existing.alive():
                return {"ok": True, "method": "terminal.start", "session": name, "pid": existing.proc.pid, "already_running": True}
            if existing is not None:
                existing.kill()
                self._sessions.pop(name, None)
            if len(self._sessions) >= MAX_SESSIONS:
                raise TerminalError("too_many_sessions", f"At most {MAX_SESSIONS} terminal sessions can run at once.")
            kind = self._shell_kind(shell)
            try:
                sess = _Session(name, kind, start_dir)
            except OSError as exc:
                raise TerminalError("start_failed", f"The shell could not start: {type(exc).__name__}") from exc
            self._sessions[name] = sess
        self._emit("terminal.started", {"session": name, "pid": sess.proc.pid})
        return {"ok": True, "method": "terminal.start", "session": name, "pid": sess.proc.pid, "shell": kind}

    def _get(self, session: Any) -> _Session:
        name = session_name(session)
        with self._lock:
            sess = self._sessions.get(name)
        if sess is None:
            raise TerminalError("no_session", f"No terminal session named '{name}'. Start one with terminal.start.")
        return sess

    def run(self, session: Any = "default", command: Any = "", timeout_s: Any = 30) -> dict[str, Any]:
        self._check_stop()
        if not isinstance(command, str) or not command.strip():
            raise TerminalError("bad_request", "A command is required.")
        if len(command) > MAX_COMMAND_CHARS or "\x00" in command:
            raise TerminalError("bad_request", "The command is too long or contains a null character.")
        try:
            timeout = float(timeout_s if timeout_s not in (None, "") else 30)
        except (TypeError, ValueError) as exc:
            raise TerminalError("bad_request", "timeout_s must be a number.") from exc
        timeout = max(1.0, min(120.0, timeout))
        name = session_name(session)
        with self._lock:
            if name not in self._sessions or not self._sessions[name].alive():
                # Commands started without an explicit session start it on demand.
                pass
        if name not in self._sessions or not self._sessions[name].alive():
            self.start(name)
        sess = self._get(name)
        nonce = uuid.uuid4().hex[:12]
        token = f"__JARVIS_DONE_{nonce}__"
        newline = "\r\n" if sess.kind in ("cmd", "powershell") else "\n"
        body = command.replace("\r\n", "\n").replace("\r", "\n")
        payload = body + newline + marker_command(sess.kind, nonce) + newline
        with sess.cond:
            sess.buffer = ""
        sess.send(payload)
        deadline = time.monotonic() + timeout
        pattern = re.compile(re.escape(token) + r"[ \t]+(-?\d+)")
        while True:
            if self._should_stop():
                sess.kill()
                with self._lock:
                    self._sessions.pop(name, None)
                raise TerminalError("stopped", "JARVIS was stopped by the user.")
            with sess.cond:
                match = pattern.search(sess.buffer)
                if match:
                    start = match.start()
                    raw_out = sess.buffer[:start]
                    consumed = match.end()
                    # Drop the rest of the marker line and anything after it for the next command.
                    rest = sess.buffer[consumed:]
                    nl = rest.find("\n")
                    sess.buffer = rest[nl + 1:] if nl >= 0 else ""
                    exit_code = int(match.group(1))
                    break
                if sess.eof:
                    raw_out = sess.buffer
                    sess.buffer = ""
                    exit_code = int(sess.proc.returncode if sess.proc.returncode is not None else -1)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    sess.kill()
                    with self._lock:
                        self._sessions.pop(name, None)
                    raise TerminalError("timeout", f"The command did not finish in {timeout:g} seconds. The session was stopped.")
                sess.cond.wait(min(0.1, remaining))
        output = raw_out.replace("\r\n", "\n").replace("\r", "")
        cleaned = "\n".join(line for line in output.split("\n") if token not in line).strip("\n")
        truncated = len(cleaned) > MAX_OUTPUT_CHARS
        if truncated:
            cleaned = cleaned[:MAX_OUTPUT_CHARS] + "\n... (output cut)"
        run_id = uuid.uuid4().hex[:12]
        record = {
            "run_id": run_id, "session": name, "command": body, "exit_code": exit_code,
            "stdout": cleaned, "truncated": truncated, "at": time.time(),
        }
        with self._lock:
            self._runs.append(record)
        sess.last = record
        if not sess.alive():
            with self._lock:
                self._sessions.pop(name, None)
            sess.kill()
        self._emit("terminal.output", {"session": name, "run_id": run_id, "exit_code": exit_code})
        return {"ok": True, "method": "terminal.run", **record}

    def read(self, session: Any = "default") -> dict[str, Any]:
        name = session_name(session)
        with self._lock:
            sess = self._sessions.get(name)
            last = next((r for r in reversed(self._runs) if r["session"] == name), None)
        if sess is None and last is None:
            raise TerminalError("no_session", f"No terminal session named '{name}'.")
        return {
            "ok": True, "method": "terminal.read", "session": name,
            "alive": bool(sess and sess.alive()), "last": dict(last) if last else None,
            "pending": (sess.buffer[-2000:] if sess else ""),
        }

    def list(self) -> dict[str, Any]:
        with self._lock:
            sessions = []
            for name, sess in sorted(self._sessions.items()):
                sessions.append({
                    "session": name, "alive": sess.alive(), "pid": sess.proc.pid,
                    "shell": sess.kind, "last_exit_code": (sess.last or {}).get("exit_code"),
                })
        return {"ok": True, "method": "terminal.list", "sessions": sessions}

    def stop(self, session: Any = "default") -> dict[str, Any]:
        name = session_name(session)
        with self._lock:
            sess = self._sessions.pop(name, None)
        if sess is None:
            return {"ok": True, "method": "terminal.stop", "session": name, "stopped": False}
        sess.kill()
        self._emit("terminal.stopped", {"session": name})
        return {"ok": True, "method": "terminal.stop", "session": name, "stopped": True}

    def stop_all(self) -> int:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            sess.kill()
        return len(sessions)

    def verify(self, evidence: dict[str, Any] | None, expect: dict[str, Any] | None = None) -> dict[str, Any]:
        evidence = evidence or {}
        expect = expect or {}
        checks: list[dict[str, Any]] = []
        run_id = str(evidence.get("run_id") or "")
        with self._lock:
            record = next((r for r in self._runs if r["run_id"] == run_id), None)
        checks.append({"name": "run_recorded", "ok": record is not None and record.get("session") == evidence.get("session"), "detail": run_id})
        if record is not None:
            checks.append({"name": "exit_code_recorded", "ok": record.get("exit_code") == evidence.get("exit_code"), "detail": str(record.get("exit_code"))})
            if "exit_code" in expect and expect.get("exit_code") is not None:
                want = int(expect["exit_code"])
                checks.append({"name": "exit_code_expected", "ok": record.get("exit_code") == want, "detail": f"wanted {want}"})
            else:
                checks.append({"name": "exit_code_zero", "ok": record.get("exit_code") == 0, "detail": str(record.get("exit_code"))})
            for needle in (expect.get("stdout_contains") or []):
                checks.append({"name": "stdout_contains", "ok": str(needle) in str(record.get("stdout") or ""), "detail": str(needle)[:120]})
        verified = bool(checks) and all(c["ok"] for c in checks)
        return {"verified": verified, "state": "verified" if verified else "failed", "checks": checks, "method": "terminal.run", "evidence": {"run_id": run_id, "exit_code": evidence.get("exit_code")}}
