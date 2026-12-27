"""Small user-only secret store for connector tokens.

With the H5 vault (vault=...): tokens live in vault.json (encrypted) under
connector:<id>; the old connector-secrets.json is read only as a fallback.
Without a vault: DPAPI on Windows, file mode 0600 elsewhere (old behavior).
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from ..protect import ProtectError, dpapi


class SecretStoreError(RuntimeError):
    pass


class SecretStore:
    def __init__(self, path: Path | str, vault: Any = None, use_vault: Callable[[], bool] | bool | None = None):
        self.path = Path(path)
        self.vault = vault
        self.use_vault = use_vault
        self._lock = __import__("threading").RLock()

    def _vault_on(self) -> bool:
        if self.vault is None:
            return False
        flag = self.use_vault() if callable(self.use_vault) else self.use_vault
        return True if flag is None else bool(flag)

    # ---------- old file store ----------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        try:
            blob = base64.b64decode(raw.get("blob") or "")
            if raw.get("protected") is True and os.name == "nt":
                blob = dpapi(blob, encrypt=False)
            data = json.loads(blob.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data).encode("utf-8")
        protected = os.name == "nt"
        if protected:
            try:
                payload = dpapi(payload, encrypt=True)
            except ProtectError as exc:
                raise SecretStoreError("Windows could not protect the connector secrets.") from exc
        record = {"version": 1, "protected": protected, "blob": base64.b64encode(payload).decode("ascii")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="connector-secrets-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ---------- public ----------
    def all(self) -> dict[str, Any]:
        """Every legacy entry (used once by the vault migration)."""
        with self._lock:
            return self._load()

    def get(self, connector_id: str) -> dict[str, Any]:
        with self._lock:
            if self._vault_on():
                raw = self.vault.get(f"connector:{connector_id}")
                if raw:
                    try:
                        data = json.loads(raw)
                        return dict(data) if isinstance(data, dict) else {}
                    except ValueError:
                        return {}
            value = self._load().get(connector_id)
            return dict(value) if isinstance(value, dict) else {}

    def set(self, connector_id: str, creds: dict[str, Any]) -> None:
        with self._lock:
            if self._vault_on():
                self.vault.set(f"connector:{connector_id}", json.dumps(creds))
                data = self._load()
                if connector_id in data:
                    data.pop(connector_id, None)
                    self._save(data)
                return
            data = self._load()
            data[connector_id] = creds
            self._save(data)

    def delete(self, connector_id: str) -> None:
        with self._lock:
            if self.vault is not None:
                self.vault.delete(f"connector:{connector_id}")
            data = self._load()
            if connector_id in data:
                data.pop(connector_id, None)
                self._save(data)
