"""J4: privacy consent record. Local only: privacy.json in JARVIS_HOME.

The policy and terms text lives in PRIVACY.md and TERMS.md next to the code and in the
installer. This module only records which policy version the user accepted and when.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import jarvis_home

# Bump together with PRIVACY.md and TERMS.md ("Version" line).
POLICY_VERSION = "1"
DOCUMENTS = {"privacy": "PRIVACY.md", "terms": "TERMS.md"}


class PrivacyError(ValueError):
    """The consent request is not valid."""


class ConsentStore:
    VERSION = 1

    def __init__(self, home: Path | str | None = None):
        self.home = Path(home) if home is not None else jarvis_home()
        self.path = self.home / "privacy.json"

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PrivacyError("privacy.json could not be read as JSON. Accept the policy again.") from exc
        if not isinstance(raw, dict):
            raise PrivacyError("privacy.json must be an object.")
        return raw

    def status(self) -> dict[str, Any]:
        raw = self._read()
        accepted = raw.get("accepted") is True
        version = str(raw.get("policy_version") or "")
        return {
            "policy_version": POLICY_VERSION,
            "accepted": accepted,
            "current": accepted and version == POLICY_VERSION,
            "accepted_version": version,
            "accepted_at": str(raw.get("accepted_at") or ""),
            "accepted_by": str(raw.get("accepted_by") or ""),
            "withdrawn_at": str(raw.get("withdrawn_at") or ""),
            "documents": dict(DOCUMENTS),
        }

    def accept(self, name: str = "") -> dict[str, Any]:
        if not isinstance(name, str) or len(name) > 120:
            raise PrivacyError("name must be text of 120 characters or fewer.")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._write({
            "version": self.VERSION,
            "policy_version": POLICY_VERSION,
            "accepted": True,
            "accepted_at": now,
            "accepted_by": name.strip(),
            "withdrawn_at": "",
        })
        return self.status()

    def withdraw(self) -> dict[str, Any]:
        raw = self._read()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._write({
            "version": self.VERSION,
            "policy_version": str(raw.get("policy_version") or ""),
            "accepted": False,
            "accepted_at": str(raw.get("accepted_at") or ""),
            "accepted_by": str(raw.get("accepted_by") or ""),
            "withdrawn_at": now,
        })
        return self.status()

    def _write(self, payload: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="privacy-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
