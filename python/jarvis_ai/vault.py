"""Encrypted local vault for provider keys and connector tokens (feature H5).

One file, vault.json, holds all secrets encrypted. The encryption is
ChaCha20-Poly1305 (RFC 8439) with a random 32-byte data key. The data key lives
in vault.key:
- Windows: wrapped with DPAPI, so only the signed-in Windows account can open it.
- Other systems: file mode 0600, or the JARVIS_VAULT_KEY environment variable
  (base64 of 32 bytes) when the user keeps the key outside the disk.

Secrets are written atomically. A changed or damaged vault fails with VaultError
instead of returning wrong data.
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import secrets as _secrets
import struct
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .config import ConfigStore, key_hint
from .protect import ProtectError, dpapi


class VaultError(RuntimeError):
    """The vault is damaged, changed or its key is missing."""


# ---------- ChaCha20-Poly1305 (RFC 8439), standard library only ----------
def _rotl32(value: int, bits: int) -> int:
    return ((value << bits) & 0xFFFFFFFF) | (value >> (32 - bits))


def _quarter(state: list[int], a: int, b: int, c: int, d: int) -> None:
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & 0xFFFFFFFF
    state[d] = _rotl32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & 0xFFFFFFFF
    state[b] = _rotl32(state[b] ^ state[c], 7)


def chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    if len(key) != 32 or len(nonce) != 12:
        raise VaultError("ChaCha20 needs a 32-byte key and a 12-byte nonce.")
    state = list(struct.unpack("<4I", b"expand 32-byte k"))
    state += list(struct.unpack("<8I", key))
    state += [counter & 0xFFFFFFFF]
    state += list(struct.unpack("<3I", nonce))
    work = list(state)
    for _ in range(10):
        _quarter(work, 0, 4, 8, 12)
        _quarter(work, 1, 5, 9, 13)
        _quarter(work, 2, 6, 10, 14)
        _quarter(work, 3, 7, 11, 15)
        _quarter(work, 0, 5, 10, 15)
        _quarter(work, 1, 6, 11, 12)
        _quarter(work, 2, 7, 8, 13)
        _quarter(work, 3, 4, 9, 14)
    out = [(work[i] + state[i]) & 0xFFFFFFFF for i in range(16)]
    return struct.pack("<16I", *out)


def _chacha20_xor(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    for offset in range(0, len(data), 64):
        block = chacha20_block(key, counter, nonce)
        counter = (counter + 1) & 0xFFFFFFFF
        chunk = data[offset:offset + 64]
        out.extend(b ^ k for b, k in zip(chunk, block))
    return bytes(out)


def poly1305(key: bytes, data: bytes) -> bytes:
    if len(key) != 32:
        raise VaultError("Poly1305 needs a 32-byte key.")
    r = int.from_bytes(key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key[16:32], "little")
    prime = (1 << 130) - 5
    acc = 0
    for offset in range(0, len(data), 16):
        block = data[offset:offset + 16]
        number = int.from_bytes(block + b"\x01", "little")
        acc = ((acc + number) * r) % prime
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def _pad16(data: bytes) -> bytes:
    return b"\x00" * ((16 - len(data) % 16) % 16)


def aead_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """Return ciphertext followed by the 16-byte Poly1305 tag."""
    one_time = chacha20_block(key, 0, nonce)[:32]
    ciphertext = _chacha20_xor(key, 1, nonce, plaintext)
    mac_data = aad + _pad16(aad) + ciphertext + _pad16(ciphertext) + struct.pack("<QQ", len(aad), len(ciphertext))
    return ciphertext + poly1305(one_time, mac_data)


def aead_decrypt(key: bytes, nonce: bytes, sealed: bytes, aad: bytes = b"") -> bytes:
    if len(sealed) < 16:
        raise VaultError("The encrypted data is too short.")
    ciphertext, tag = sealed[:-16], sealed[-16:]
    one_time = chacha20_block(key, 0, nonce)[:32]
    mac_data = aad + _pad16(aad) + ciphertext + _pad16(ciphertext) + struct.pack("<QQ", len(aad), len(ciphertext))
    if not hmac.compare_digest(poly1305(one_time, mac_data), tag):
        raise VaultError("The vault could not be verified. It may be damaged or changed.")
    return _chacha20_xor(key, 1, nonce, ciphertext)


# ---------- the vault ----------
_AAD = b"jarvis-vault-v1"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + "-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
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


class Vault:
    VERSION = 1

    def __init__(self, home: Path | str):
        self.home = Path(home)
        self.path = self.home / "vault.json"
        self.key_path = self.home / "vault.key"
        self._key: bytes | None = None

    # ---------- key handling ----------
    def _env_key(self) -> bytes | None:
        raw = os.environ.get("JARVIS_VAULT_KEY", "").strip()
        if not raw:
            return None
        try:
            key = base64.b64decode(raw, validate=True)
        except Exception as exc:
            raise VaultError("JARVIS_VAULT_KEY must be base64 of 32 bytes.") from exc
        if len(key) != 32:
            raise VaultError("JARVIS_VAULT_KEY must be base64 of 32 bytes.")
        return key

    def _key_material(self, create: bool) -> bytes:
        if self._key is not None:
            return self._key
        env = self._env_key()
        if env is not None:
            self._key = env
            return env
        if self.key_path.exists():
            try:
                raw = json.loads(self.key_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise VaultError("vault.key could not be read.") from exc
            if not isinstance(raw, dict):
                raise VaultError("vault.key is not valid.")
            try:
                blob = base64.b64decode(str(raw.get("key") or ""))
            except Exception as exc:
                raise VaultError("vault.key is not valid.") from exc
            protection = str(raw.get("protection") or "")
            if protection == "dpapi":
                try:
                    blob = dpapi(blob, encrypt=False)
                except ProtectError as exc:
                    raise VaultError("The vault key needs the Windows account that created it.") from exc
            elif protection != "file":
                raise VaultError("vault.key uses an unknown protection.")
            if len(blob) != 32:
                raise VaultError("vault.key has the wrong length.")
            self._key = blob
            return blob
        if not create:
            raise VaultError("The vault key is missing.")
        key = _secrets.token_bytes(32)
        if os.name == "nt":
            try:
                record = {"version": 1, "protection": "dpapi", "key": base64.b64encode(dpapi(key, encrypt=True)).decode("ascii")}
            except ProtectError as exc:
                raise VaultError("Windows could not protect the vault key.") from exc
        else:
            record = {"version": 1, "protection": "file", "key": base64.b64encode(key).decode("ascii")}
        _atomic_write(self.key_path, json.dumps(record))
        self._key = key
        return key

    def key_protection(self) -> str:
        if self._env_key() is not None:
            return "env-key"
        if self.key_path.exists():
            try:
                raw = json.loads(self.key_path.read_text(encoding="utf-8"))
                return str(raw.get("protection") or "unknown")
            except (OSError, ValueError):
                return "unreadable"
        return "none"

    # ---------- encrypted data ----------
    def _load(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VaultError("vault.json could not be read.") from exc
        if not isinstance(raw, dict) or raw.get("version") != self.VERSION:
            raise VaultError("vault.json has an unsupported format.")
        try:
            blob = base64.b64decode(str(raw.get("data") or ""), validate=True)
        except Exception as exc:
            raise VaultError("vault.json is not valid.") from exc
        if len(blob) < 12 + 16:
            raise VaultError("vault.json is not valid.")
        key = self._key_material(create=False)
        plain = aead_decrypt(key, blob[:12], blob[12:], _AAD)
        try:
            data = json.loads(plain.decode("utf-8"))
        except Exception as exc:
            raise VaultError("The vault contents are not valid.") from exc
        if not isinstance(data, dict):
            raise VaultError("The vault contents are not valid.")
        return {str(k): str(v) for k, v in data.items()}

    def _save(self, data: dict[str, str]) -> None:
        key = self._key_material(create=True)
        nonce = _secrets.token_bytes(12)
        sealed = aead_encrypt(key, nonce, json.dumps(data, separators=(",", ":")).encode("utf-8"), _AAD)
        record = {"version": self.VERSION, "protection": self.key_protection(), "data": base64.b64encode(nonce + sealed).decode("ascii")}
        _atomic_write(self.path, json.dumps(record))

    # ---------- public API ----------
    def names(self) -> list[str]:
        return sorted(self._load().keys())

    def get(self, name: str) -> str | None:
        return self._load().get(name)

    def set(self, name: str, value: str) -> None:
        if not isinstance(name, str) or not name.strip() or not isinstance(value, str):
            raise VaultError("A vault entry needs a name and a text value.")
        data = self._load()
        data[name] = value
        self._save(data)

    def delete(self, name: str) -> None:
        data = self._load()
        if name in data:
            data.pop(name, None)
            self._save(data)

    def status(self) -> dict[str, Any]:
        """Safe status: never returns a secret value."""
        out: dict[str, Any] = {"exists": self.path.exists(), "encrypted": True, "key_protection": self.key_protection(), "entries": 0, "error": ""}
        try:
            out["entries"] = len(self._load()) if self.path.exists() else 0
        except VaultError as exc:
            out["error"] = str(exc)
        return out


# ---------- move old plaintext secrets into the vault (idempotent) ----------
def encrypt_existing_secrets(home: Path | str, vault: Vault | None = None) -> dict[str, int]:
    """Move provider keys and connector tokens from old files into the vault.

    providers.json keeps key ids, labels and hints plus a vault reference.
    connector-secrets.json is removed after its entries move. Safe to call again.
    """
    from .connectors.secrets import SecretStore  # local import: avoids a cycle at module load

    home = Path(home)
    vault = vault or Vault(home)
    moved = {"provider_keys": 0, "connectors": 0}
    prov_path = home / "providers.json"
    if prov_path.exists():
        try:
            raw = json.loads(prov_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VaultError("providers.json could not be read.") from exc
        changed = False
        if isinstance(raw, dict) and isinstance(raw.get("providers"), list):
            for p in raw["providers"]:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "").strip().lower()
                keys = p.get("keys")
                if not isinstance(keys, list):
                    continue
                out: list[Any] = []
                for k in keys:
                    if isinstance(k, str):
                        k = {"id": uuid.uuid4().hex[:8], "value": k, "label": ""}
                    if not isinstance(k, dict):
                        continue
                    entry = dict(k)
                    key_id = str(entry.get("id") or uuid.uuid4().hex[:8])
                    entry["id"] = key_id
                    value = str(entry.get("value") or "")
                    if value:
                        ref = f"provider:{pid}:{key_id}"
                        vault.set(ref, value)
                        entry["vault_ref"] = ref
                        entry["hint"] = key_hint(value)
                        entry.pop("value", None)
                        moved["provider_keys"] += 1
                        changed = True
                    out.append(entry)
                p["keys"] = out
        if changed:
            _atomic_write(prov_path, json.dumps(raw, indent=2))
    sec_path = home / "connector-secrets.json"
    if sec_path.exists():
        legacy = SecretStore(sec_path).all()
        if legacy:
            for cid, creds in legacy.items():
                if isinstance(creds, dict) and creds:
                    vault.set(f"connector:{cid}", json.dumps(creds))
                    moved["connectors"] += 1
            try:
                sec_path.unlink()
            except OSError as exc:
                raise VaultError("connector-secrets.json could not be removed after moving its entries.") from exc
    scrub_backups(home)
    return moved


SECRET_FILE_NAMES = ("providers.json", "connector-secrets.json", "vault.json", "vault.key")


def scrub_backups(home: Path | str) -> int:
    """Remove secret-bearing copies from migration backups once secrets are in the vault."""
    home = Path(home)
    backups = home / "backups"
    if not backups.exists():
        return 0
    removed = 0
    for folder in backups.iterdir():
        if not folder.is_dir():
            continue
        for name in SECRET_FILE_NAMES:
            target = folder / name
            if target.exists():
                try:
                    target.unlink()
                    removed += 1
                except OSError:
                    pass
    return removed
