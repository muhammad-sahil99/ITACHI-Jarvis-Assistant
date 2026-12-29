"""H7: app lock. One password and one recovery code, stored only as salted
PBKDF2-SHA256 hashes in `lock.json` (atomic write, 0600). The recovery code is
shown once when it is made and rotates after every recovery. Five wrong
attempts cause a pause (60 s, then 300 s from ten attempts). Local only:
no Windows Hello or face sign-in is built here."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

ITERATIONS = 200_000
MIN_PASSWORD = 10
MAX_PASSWORD = 128
ATTEMPTS_BEFORE_PAUSE = 5
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I


class LockError(Exception):
    """The lock request failed. `code` tells the app what happened."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _salted(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS).hex()


def _new_salt() -> str:
    return secrets.token_hex(16)


def _new_recovery_code() -> str:
    chars = [secrets.choice(_CODE_ALPHABET) for _ in range(16)]
    return "-".join("".join(chars[i:i + 4]) for i in range(0, 16, 4))


def normalize_code(value: Any) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


class LockStore:
    VERSION = 1

    def __init__(self, home: Path | str, clock: Callable[[], float] = time.time):
        self.home = Path(home)
        self.path = self.home / "lock.json"
        self.clock = clock

    # ---------- storage ----------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": self.VERSION, "enabled": False, "failed_attempts": 0, "locked_until": 0}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LockError("bad_request", "lock.json could not be read as JSON. Move the file aside to reset the lock.") from exc
        if not isinstance(raw, dict):
            raise LockError("bad_request", "lock.json is damaged. Move the file aside to reset the lock.")
        return raw

    def _save(self, raw: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        raw["version"] = self.VERSION
        fd, tmp = tempfile.mkstemp(prefix="lock-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(raw, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _configured(self, raw: dict[str, Any]) -> bool:
        return bool(raw.get("password_hash") and raw.get("password_salt"))

    def _require_password(self, password: Any, name: str = "password") -> str:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD or len(password) > MAX_PASSWORD:
            raise LockError("weak_password", f"{name} must be text of {MIN_PASSWORD} to {MAX_PASSWORD} characters.")
        if not password.strip():
            raise LockError("weak_password", f"{name} must not be only spaces.")
        return password

    def _require_code(self, code: Any) -> str:
        clean = normalize_code(code)
        if len(clean) < 12 or len(clean) > 64:
            raise LockError("bad_request", "The recovery code must have at least 12 letters or digits.")
        return clean

    # ---------- status ----------
    def status(self) -> dict[str, Any]:
        raw = self._load()
        now = self.clock()
        locked_until = float(raw.get("locked_until") or 0)
        configured = self._configured(raw)
        return {
            "configured": configured,
            "enabled": configured and raw.get("enabled") is True,
            "locked": locked_until > now,
            "locked_until": locked_until if locked_until > now else 0,
            "retry_after_s": max(0, math.ceil(locked_until - now)) if locked_until > now else 0,
            "failed_attempts": int(raw.get("failed_attempts") or 0),
            "has_recovery": bool(raw.get("recovery_hash") and raw.get("recovery_salt")),
            "windows_hello": False,
            "face": False,
            "updated_at": raw.get("updated_at", 0),
            "note": "Local password and recovery code only. Windows Hello and face sign-in are not built.",
        }

    # ---------- attempts ----------
    def _throttle(self, raw: dict[str, Any], now: float) -> None:
        locked_until = float(raw.get("locked_until") or 0)
        if locked_until > now:
            wait = math.ceil(locked_until - now)
            raise LockError("locked", f"Too many failed attempts. Wait {wait} seconds before trying again.")

    def _fail(self, raw: dict[str, Any], now: float, message: str = "Wrong password.") -> None:
        attempts = int(raw.get("failed_attempts") or 0) + 1
        raw["failed_attempts"] = attempts
        raw["updated_at"] = now
        if attempts >= ATTEMPTS_BEFORE_PAUSE:
            pause = 300 if attempts >= 10 else 60
            raw["locked_until"] = now + pause
            self._save(raw)
            raise LockError("locked", f"{message} Paused for {pause} seconds after {attempts} failed attempts.")
        left = ATTEMPTS_BEFORE_PAUSE - attempts
        self._save(raw)
        raise LockError("bad_password", f"{message} {left} attempt(s) left before a pause.")

    def _clear_failures(self, raw: dict[str, Any]) -> None:
        raw["failed_attempts"] = 0
        raw["locked_until"] = 0

    def _matches(self, password: str, salt: str, expected: str) -> bool:
        try:
            actual = _salted(password, bytes.fromhex(salt))
        except ValueError:
            return False
        return hmac.compare_digest(actual, str(expected or ""))

    # ---------- actions ----------
    def setup(self, password: Any, recovery_code: Any = None) -> dict[str, Any]:
        clean = self._require_password(password)
        raw = self._load()
        if self._configured(raw):
            raise LockError("exists", "The app lock is already set. Change it or disable it first.")
        generated = recovery_code in (None, "")
        code = _new_recovery_code() if generated else self._require_code(recovery_code)
        code_clean = normalize_code(code)
        now = self.clock()
        password_salt = _new_salt()
        recovery_salt = _new_salt()
        raw.update({
            "enabled": True,
            "password_salt": password_salt, "password_hash": _salted(clean, bytes.fromhex(password_salt)),
            "recovery_salt": recovery_salt, "recovery_hash": _salted(code_clean, bytes.fromhex(recovery_salt)),
            "created_at": raw.get("created_at") or now, "updated_at": now,
        })
        self._clear_failures(raw)
        self._save(raw)
        return {
            "ok": True, "status": self.status(),
            "recovery_code": code if generated else "", "recovery_code_shown_once": generated,
            "note": "Write the recovery code down now. It is stored only as a hash and will not be shown again." if generated
                    else "The recovery code you gave is saved as a hash.",
        }

    def unlock(self, password: Any) -> dict[str, Any]:
        raw = self._load()
        now = self.clock()
        if not self._configured(raw):
            raise LockError("not_configured", "No app lock is set up.")
        self._throttle(raw, now)
        if not isinstance(password, str) or not self._matches(password, str(raw.get("password_salt") or ""), str(raw.get("password_hash") or "")):
            self._fail(raw, now)
        self._clear_failures(raw)
        raw["updated_at"] = now
        self._save(raw)
        return {"ok": True, "unlocked": True, "status": self.status()}

    def change(self, current: Any, new_password: Any) -> dict[str, Any]:
        raw = self._load()
        now = self.clock()
        if not self._configured(raw):
            raise LockError("not_configured", "No app lock is set up.")
        self._throttle(raw, now)
        if not isinstance(current, str) or not self._matches(current, str(raw.get("password_salt") or ""), str(raw.get("password_hash") or "")):
            self._fail(raw, now)
        clean = self._require_password(new_password, "new_password")
        salt = _new_salt()
        raw["password_salt"] = salt
        raw["password_hash"] = _salted(clean, bytes.fromhex(salt))
        self._clear_failures(raw)
        raw["updated_at"] = now
        self._save(raw)
        return {"ok": True, "status": self.status()}

    def recover(self, recovery_code: Any, new_password: Any) -> dict[str, Any]:
        raw = self._load()
        now = self.clock()
        if not self._configured(raw):
            raise LockError("not_configured", "No app lock is set up.")
        self._throttle(raw, now)
        if not raw.get("recovery_hash") or not raw.get("recovery_salt"):
            raise LockError("no_recovery", "No recovery code is saved for this lock.")
        clean_code = normalize_code(recovery_code)
        if not clean_code or not self._matches(clean_code, str(raw.get("recovery_salt")), str(raw.get("recovery_hash"))):
            self._fail(raw, now, "Wrong recovery code.")
        clean = self._require_password(new_password, "new_password")
        password_salt = _new_salt()
        new_code = _new_recovery_code()
        recovery_salt = _new_salt()
        raw["password_salt"] = password_salt
        raw["password_hash"] = _salted(clean, bytes.fromhex(password_salt))
        raw["recovery_salt"] = recovery_salt
        raw["recovery_hash"] = _salted(normalize_code(new_code), bytes.fromhex(recovery_salt))
        self._clear_failures(raw)
        raw["updated_at"] = now
        self._save(raw)
        return {
            "ok": True, "unlocked": True, "status": self.status(),
            "recovery_code": new_code, "recovery_code_shown_once": True,
            "note": "The password was replaced and a new recovery code was made. The old code no longer works.",
        }

    def disable(self, password: Any) -> dict[str, Any]:
        raw = self._load()
        now = self.clock()
        if not self._configured(raw):
            raise LockError("not_configured", "No app lock is set up.")
        self._throttle(raw, now)
        if not isinstance(password, str) or not self._matches(password, str(raw.get("password_salt") or ""), str(raw.get("password_hash") or "")):
            self._fail(raw, now)
        enabled = raw.get("enabled") is True
        for key in ("password_salt", "password_hash", "recovery_salt", "recovery_hash"):
            raw.pop(key, None)
        raw["enabled"] = False
        self._clear_failures(raw)
        raw["updated_at"] = now
        self._save(raw)
        return {"ok": True, "was_enabled": enabled, "status": self.status()}

    def enable(self) -> dict[str, Any]:
        raw = self._load()
        if not self._configured(raw):
            raise LockError("not_configured", "Set up a lock before turning it on.")
        raw["enabled"] = True
        raw["updated_at"] = self.clock()
        self._save(raw)
        return {"ok": True, "status": self.status()}
