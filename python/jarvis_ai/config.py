"""User-owned configuration. No key is ever shipped in source."""
from __future__ import annotations

import copy
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any


def jarvis_home() -> Path:
    override = os.environ.get("JARVIS_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Jarvis"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "jarvis"


DEFAULT_PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "freellmapi",
        "label": "freellmapi",
        "type": "openai_compatible",
        "base_url": "",
        "models_path": "/models",
        "models": [],
        "enabled": True,
        "priority": 100,
        "managed_quotas": True,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "gemini",
        "label": "Google Gemini",
        "type": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "enabled": True,
        "priority": 60,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude",
        "type": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "models": ["claude-sonnet-4-5", "claude-haiku-4-5"],
        "enabled": True,
        "priority": 60,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "type": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4.1", "gpt-4.1-mini", "gpt-4o"],
        "enabled": True,
        "priority": 60,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "type": "openai_compatible",
        "base_url": "https://openrouter.ai/api/v1",
        "models": [],
        "enabled": True,
        "priority": 50,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "groq",
        "label": "Groq",
        "type": "openai_compatible",
        "base_url": "https://api.groq.com/openai/v1",
        "models": [],
        "enabled": True,
        "priority": 50,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "type": "openai_compatible",
        "base_url": "https://api.deepseek.com/v1",
        "models": [],
        "enabled": True,
        "priority": 50,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "mistral",
        "label": "Mistral",
        "type": "openai_compatible",
        "base_url": "https://api.mistral.ai/v1",
        "models": [],
        "enabled": True,
        "priority": 50,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "xai",
        "label": "xAI",
        "type": "openai_compatible",
        "base_url": "https://api.x.ai/v1",
        "models": [],
        "enabled": True,
        "priority": 50,
        "managed_quotas": False,
        "requires_key": True,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
    {
        "id": "ollama",
        "label": "Ollama (local)",
        "type": "openai_compatible",
        "base_url": "http://127.0.0.1:11434/v1",
        "models": [],
        "enabled": True,
        "priority": 40,
        "managed_quotas": False,
        "requires_key": False,
        "keys": [],
        "model_info": {},
        "extra": {},
    },
]


def default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "providers": copy.deepcopy(DEFAULT_PROVIDERS),
        "routing": {
            "default_purpose": "chef",
            "allow_paid": True,
            "max_attempts": 4,
            "model_preferences": {},
            # D4: easy/hard difficulty routing. easy_max_tokens counts non-system prompt tokens.
            "difficulty": {"enabled": True, "easy_max_tokens": 350, "easy_max_chars": 1200},
        },
    }


def _merge_provider(base: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    merged.update(new or {})
    merged["id"] = str(merged.get("id", "")).strip().lower()
    merged["models"] = [str(m) for m in (merged.get("models") or []) if str(m).strip()]
    merged["keys"] = list(merged.get("keys") or [])
    merged["model_info"] = dict(merged.get("model_info") or {})
    merged["extra"] = dict(merged.get("extra") or {})
    return merged


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge a user file with defaults. Unknown providers are kept."""
    out = default_config()
    raw = raw or {}
    if isinstance(raw.get("routing"), dict):
        out["routing"].update(raw["routing"])
    by_id = {p["id"]: p for p in out["providers"]}
    incoming = raw.get("providers") or []
    if isinstance(incoming, dict):
        incoming = list(incoming.values())
    for item in incoming:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id", "")).strip().lower()
        if not pid:
            continue
        base = by_id.get(pid, {
            "id": pid, "label": pid, "type": "openai_compatible",
            "base_url": "", "models": [], "enabled": True, "priority": 50,
            "managed_quotas": False, "requires_key": True, "keys": [],
            "model_info": {}, "extra": {},
        })
        merged = _merge_provider(base, item)
        by_id[pid] = merged
    out["providers"] = list(by_id.values())
    for p in out["providers"]:
        seen = set()
        clean_keys = []
        for k in p.get("keys", []):
            if isinstance(k, str):
                k = {"id": uuid.uuid4().hex[:8], "value": k, "label": ""}
            if not isinstance(k, dict):
                continue
            value = k.get("value")
            ref = k.get("vault_ref")
            if not value and not ref:
                continue
            key_id = str(k.get("id") or uuid.uuid4().hex[:8])
            if key_id in seen:
                key_id = uuid.uuid4().hex[:8]
            seen.add(key_id)
            entry: dict[str, Any] = {"id": key_id, "label": str(k.get("label", ""))}
            # D2: per-key manual limits (rpm, rpd, tpm, requests, tokens) survive reloads.
            if isinstance(k.get("limits"), dict) and k["limits"]:
                entry["limits"] = dict(k["limits"])
            if value:
                entry["value"] = str(value)
            if ref:
                entry["vault_ref"] = str(ref)
            if k.get("hint"):
                entry["hint"] = str(k.get("hint"))
            clean_keys.append(entry)
        p["keys"] = clean_keys
    return out


class ConfigStore:
    def __init__(self, home: Path | str | None = None, vault: Any = None, encrypt_keys: Any = None):
        self.home = Path(home) if home is not None else jarvis_home()
        self.path = self.home / "providers.json"
        # H5 vault is optional. When given, key values live in the vault and the
        # file keeps only id, label, hint and vault_ref. encrypt_keys may be a
        # bool or a callable (feature switch), so the switch can change at runtime.
        self.vault = vault
        self.encrypt_keys = encrypt_keys if encrypt_keys is not None else (vault is not None)
        self.last_vault_error = ""

    def _encrypting(self) -> bool:
        if self.vault is None:
            return False
        flag = self.encrypt_keys() if callable(self.encrypt_keys) else self.encrypt_keys
        return bool(flag)

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return default_config()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        cfg = normalize_config(raw)
        if self.vault is not None:
            for p in cfg["providers"]:
                resolved = []
                for k in p["keys"]:
                    value = str(k.get("value") or "")
                    ref = k.get("vault_ref")
                    if not value and ref:
                        try:
                            value = self.vault.get(str(ref)) or ""
                        except Exception as exc:  # vault damaged: keep running, report honestly
                            self.last_vault_error = str(exc)
                            value = ""
                    if value:
                        entry = {"id": k["id"], "value": value, "label": k.get("label", "")}
                        if isinstance(k.get("limits"), dict) and k["limits"]:
                            entry["limits"] = dict(k["limits"])
                        resolved.append(entry)
                p["keys"] = resolved
        return cfg

    def save(self, config: dict[str, Any]) -> dict[str, Any]:
        runtime = normalize_config(config)
        disk = copy.deepcopy(runtime)
        if self.vault is not None:
            encrypt = self._encrypting()
            for p in disk["providers"]:
                stored = []
                for k in p["keys"]:
                    value = str(k.get("value") or "")
                    ref = k.get("vault_ref")
                    entry: dict[str, Any] = {"id": k["id"], "label": k.get("label", "")}
                    if isinstance(k.get("limits"), dict) and k["limits"]:
                        entry["limits"] = dict(k["limits"])
                    if encrypt and value:
                        ref = f"provider:{p['id']}:{k['id']}"
                        self.vault.set(ref, value)
                        entry["vault_ref"] = ref
                        entry["hint"] = key_hint(value)
                    elif ref:
                        entry["vault_ref"] = ref
                        entry["hint"] = k.get("hint") or (key_hint(value) if value else "")
                        if not encrypt and value:
                            entry["value"] = value
                    elif value:
                        entry["value"] = value
                    else:
                        continue
                    stored.append(entry)
                p["keys"] = stored
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="providers-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(disk, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return runtime

    def delete_key_secret(self, provider_id: str, key_id: str) -> None:
        if self.vault is not None:
            self.vault.delete(f"provider:{provider_id}:{key_id}")


def key_hint(value: str) -> str:
    if len(value) <= 8:
        return "****"
    return f"{value[:3]}...{value[-4:]}"


def redact(config: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(config)
    for p in out.get("providers", []):
        keys = []
        for k in p.get("keys", []):
            hint = key_hint(k["value"]) if k.get("value") else str(k.get("hint") or "")
            keys.append({"id": k["id"], "label": k.get("label", ""), "hint": hint, "limits": dict(k.get("limits") or {})})
        p["keys"] = keys
        p.pop("api_key", None)
    return out
