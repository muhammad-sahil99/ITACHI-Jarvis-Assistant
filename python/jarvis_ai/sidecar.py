"""Wire the C# host to providers, automation, connectors and voice."""
from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .automation.service import BROWSER_OPS, DESKTOP_OPS, OP_FEATURES, ActionError, AutomationService, platform_summary
from .bridge import BridgeError, BridgeServer
from .config import ConfigStore, jarvis_home
from .connectors.base import ConnectorError, ConnectorStatus
from .connectors.catalog import ConnectorRegistry
from .connectors.secrets import SecretStoreError
from .features import FeatureError, FeatureStore
from .migrations import DATA_VERSION, MigrationError, run_migrations
from .providers import ProviderError, ProviderService
from .vault import Vault, VaultError, encrypt_existing_secrets
from .voice import VoiceError, VoiceService

PROTOCOL_VERSION = 1


class Dispatcher:
    def __init__(self, home: Path | str | None = None, transport: Any = None, emit: Any = None):
        self.home = Path(home) if home is not None else jarvis_home()
        self.emit = emit or (lambda _n, _d: None)
        # Bring user data up to date before any store reads it. A failed step keeps old data.
        self.migration_state: dict[str, Any] = {"version": 0, "target": DATA_VERSION, "migrated": False, "steps": []}
        self.migration_error = ""
        try:
            self.migration_state = run_migrations(self.home)
        except MigrationError as exc:
            self.migration_error = str(exc)
            print(f"JARVIS data migration was not applied: {exc}", file=sys.stderr)
        self._feature_store: FeatureStore | None = self._make_feature_store()
        # H5: one encrypted vault for provider keys and connector tokens.
        self.vault = Vault(self.home)
        self.vault_error = ""
        if self._features().is_enabled("H5"):
            try:
                encrypt_existing_secrets(self.home, self.vault)
            except VaultError as exc:
                self.vault_error = str(exc)
        self.store = ConfigStore(self.home, vault=self.vault, encrypt_keys=lambda: self._features().is_enabled("H5"))
        self.providers = ProviderService(self.store, transport=transport, emit=self.emit)

        def openai_key() -> str | None:
            for p in self.providers.config.get("providers", []):
                if p.get("id") == "openai" and p.get("keys"):
                    return str(p["keys"][0].get("value") or "") or None
            return None

        self.automation = AutomationService(
            self.home, emit=self.emit,
            features=lambda fid: self._features().is_enabled(fid),
            api_lookup=lambda host, hint: self._api_lookup(host, hint),
            skill_lookup=lambda host, name: self._skill_lookup(host, name),
        )
        self.voice = VoiceService(openai_key, self.home, transport=transport)
        self.connectors = ConnectorRegistry(
            self.automation, self.voice, self.home, emit=self.emit, transport=transport,
            vault=self.vault, use_vault=lambda: self._features().is_enabled("H5"),
        )
        self.started_at = time.time()
        self._routes = {
            "ping": self.ping, "system.info": self.info,
            "providers.get": self.providers_get, "providers.configure": self.providers_configure,
            "providers.add_key": self.providers_add_key, "providers.remove_key": self.providers_remove_key,
            "providers.introspect": self.providers_introspect, "providers.quota": self.providers_quota,
            "providers.chat": self.providers_chat, "ai.chat": self.providers_chat,
            "automation.execute": self.automation_execute, "automation.verify": self.automation_verify,
            "automation.two_factor": self.automation_two_factor,
            "automation.capabilities": self.automation_capabilities,
            "connectors.list": lambda p: self.connectors.list(),
            "connectors.status": lambda p: self.connectors.status(self._str(p, "connector_id")),
            "connectors.connect": lambda p: self.connectors.connect(self._str(p, "connector_id"), p.get("args") or {}),
            "connectors.disconnect": lambda p: self.connectors.disconnect(self._str(p, "connector_id")),
            "connectors.observe": lambda p: self.connectors.observe(self._str(p, "connector_id")),
            "connectors.act": lambda p: self.connectors.act(self._str(p, "connector_id"), self._str(p, "action"), p.get("args") or {}),
            "connectors.verify": lambda p: self.connectors.verify(self._str(p, "connector_id"), self._str(p, "action"), p.get("args") or {}, p.get("evidence") or {}),
            "connectors.recover": lambda p: self.connectors.recover(self._str(p, "connector_id")),
            "connectors.pause": lambda p: self.connectors.pause(self._str(p, "connector_id")),
            "connectors.resume": lambda p: self.connectors.resume(self._str(p, "connector_id")),
            "connectors.take_over": lambda p: self.connectors.take_over(self._str(p, "connector_id")),
            "connectors.hand_back": lambda p: self.connectors.hand_back(self._str(p, "connector_id")),
            "voice.status": lambda p: self.voice.status(), "voice.speak": lambda p: self.voice.speak(self._str(p, "text"), p.get("out_path")),
            "features.get": self.features_get, "features.set": self.features_set,
            "vault.status": self.vault_status,
            "tools.list": self.tools_list,
            "migrations.status": lambda p: {"state": self.migration_state, "error": self.migration_error},
            "system.shutdown": self.shutdown,
        }

    @staticmethod
    def _str(p: dict[str, Any], name: str) -> str:
        value = p.get(name)
        if value is None or str(value) == "":
            raise BridgeError("bad_request", f"Missing parameter: {name}")
        return str(value)

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        fn = self._routes.get(method)
        if fn is None:
            raise BridgeError("unknown_method", f"Unknown bridge method: {method}")
        try:
            return fn(params)
        except BridgeError:
            raise
        except ProviderError as exc:
            raise BridgeError(exc.code, exc.message, {"status": exc.status}) from exc
        except MigrationError as exc:
            raise BridgeError("migration", str(exc)) from exc
        except ConnectorError as exc:
            raise BridgeError(exc.code, exc.message, {"state": exc.state or "", "requires_user": bool(exc.requires_user)}) from exc
        except ActionError as exc:
            raise BridgeError(exc.code, exc.message) from exc
        except VoiceError as exc:
            raise BridgeError(exc.code, exc.message) from exc
        except SecretStoreError as exc:
            raise BridgeError("secret_store", str(exc)) from exc
        except FeatureError as exc:
            raise BridgeError("bad_request", str(exc)) from exc
        except VaultError as exc:
            raise BridgeError("vault_error", str(exc)) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise BridgeError("bad_request", f"A parameter is missing or has the wrong type: {exc}") from exc

    # ---------- handlers ----------
    def ping(self, _p: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "version": __version__, "protocol": PROTOCOL_VERSION, "python": platform.python_version(), "os": os.name}

    def info(self, _p: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": __version__, "protocol": PROTOCOL_VERSION, "home": str(self.home),
            "python": platform.python_version(), "platform": platform.platform(),
            "automation": platform_summary(), "voice": self.voice.status(),
            "data_version": self.migration_state.get("version", 0),
        }

    def providers_get(self, _p: dict[str, Any]) -> dict[str, Any]:
        return {"config": self.providers.list_redacted(), "quota": self.providers.quota(), "voice": self.voice.status(), "routing": self.providers.config.get("routing", {})}

    def providers_configure(self, p: dict[str, Any]) -> dict[str, Any]:
        pid = self._str(p, "provider_id")
        patch = p.get("patch") if isinstance(p.get("patch"), dict) else {}
        config = self.providers.configure(pid, patch)
        return {"config": config, "quota": self.providers.quota()}

    def providers_add_key(self, p: dict[str, Any]) -> dict[str, Any]:
        config = self.providers.add_key(self._str(p, "provider_id"), self._str(p, "key"), str(p.get("label") or ""))
        return {"config": config}

    def providers_remove_key(self, p: dict[str, Any]) -> dict[str, Any]:
        config = self.providers.remove_key(self._str(p, "provider_id"), self._str(p, "key_id"))
        return {"config": config}

    def providers_introspect(self, p: dict[str, Any]) -> dict[str, Any]:
        config = self.providers.introspect(self._str(p, "provider_id"))
        return {"config": config, "quota": self.providers.quota()}

    def providers_quota(self, _p: dict[str, Any]) -> dict[str, Any]:
        return {"quota": self.providers.quota()}

    def providers_chat(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.providers.chat(p)

    def automation_execute(self, p: dict[str, Any]) -> dict[str, Any]:
        result = self.automation.execute(self._str(p, "method"), p.get("args") or {})
        return result if isinstance(result, dict) else {"ok": True, "result": result}

    def automation_verify(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.automation.verify(self._str(p, "method"), p.get("args") or {})

    def automation_capabilities(self, _p: dict[str, Any]) -> dict[str, Any]:
        return platform_summary()

    def automation_two_factor(self, p: dict[str, Any]) -> dict[str, Any]:
        """Enter a one-time code the user gave directly. Never a model tool."""
        if not self._features().is_enabled("H5"):
            raise BridgeError("feature_disabled", "The H5 two-factor flow is switched off.")
        return self.automation.submit_two_factor(p)

    # ---------- switches and real tool names ----------
    def _make_feature_store(self) -> FeatureStore | None:
        return None

    def _features(self) -> FeatureStore:
        if self._feature_store is None:
            self._feature_store = FeatureStore(self.home)
        return self._feature_store

    def features_get(self, _p: dict[str, Any]) -> dict[str, Any]:
        return self._features().snapshot()

    def features_set(self, p: dict[str, Any]) -> dict[str, Any]:
        enabled = p.get("enabled")
        if not isinstance(enabled, bool):
            raise BridgeError("bad_request", "Parameter 'enabled' must be true or false.")
        fid = self._str(p, "feature_id")
        features = self._features().set(fid, enabled)
        if fid.strip().upper() == "H5" and enabled:
            # Move any remaining plaintext secrets into the vault now.
            encrypt_existing_secrets(self.home, self.vault)
        return self._features().snapshot() | {"features": features}

    def vault_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        """Vault state only; never returns a secret value."""
        status = self.vault.status()
        status["enabled"] = self._features().is_enabled("H5")
        status["error"] = status.get("error") or self.vault_error or getattr(self.store, "last_vault_error", "")
        return status

    # B6: which official API connector fits a site, and which saved skill matches a target.
    _SITE_API = {"slack.com": "slack", "notion.so": "notion", "notion.site": "notion", "linear.app": "linear", "trello.com": "trello"}

    def _api_lookup(self, host: str, hint: Any) -> dict[str, Any] | None:
        cid = ""
        if isinstance(hint, dict) and hint.get("connector"):
            cid = str(hint.get("connector")).strip().lower()
        else:
            for domain, name in self._SITE_API.items():
                if host == domain or host.endswith("." + domain):
                    cid = name
                    break
        if not cid or cid not in self.connectors.api:
            return None
        conn = self.connectors.get(cid)
        if conn.status().state != "ready":
            return None
        actions = list(getattr(conn, "actions", []) or [])
        action = str(hint.get("action") or "").strip() if isinstance(hint, dict) else ""
        if action and action not in actions:
            return None
        return {
            "connector": cid, "actions": actions,
            "method": f"connector.{cid}.{action}" if action else None,
            "reason": "This site has a connected official API connector. Prefer an API action.",
        }

    def _skill_lookup(self, host: str, name: str) -> dict[str, Any] | None:
        path = self.home / "skills.json"
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        items = raw.get("skills") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return None
        wanted = " ".join(str(name or "").split()).lower()
        for item in items:
            if not isinstance(item, dict):
                continue
            site = str(item.get("site") or "").strip().lower().rstrip(".")
            title = " ".join(str(item.get("name") or item.get("title") or item.get("goal") or "").split()).lower()
            if not site and not title:
                continue
            if wanted and title != wanted:
                continue
            if site and not (host == site or host.endswith("." + site)):
                continue
            steps = item.get("steps")
            return {
                "skill_id": str(item.get("id") or title or site)[:60], "name": title or site, "site": site,
                "steps": len(steps) if isinstance(steps, list) else 0,
                "reason": "A saved skill matches this site and target. Follow its recorded steps.",
            }
        return None

    def tools_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        """Every action the agent may name, taken from the real dispatch tables."""
        return {
            "browser": [f"browser.{op}" for op in BROWSER_OPS if op not in OP_FEATURES or self._features().is_enabled(OP_FEATURES[op])],
            "desktop": [f"desktop.{op}" for op in DESKTOP_OPS],
            "connectors": {cid: [f"connector.{cid}.{action}" for action in actions] for cid, actions in self.connectors.actions().items()},
            "memory": ["memory.remember", "memory.forget"],
        }

    def shutdown(self, _p: dict[str, Any]) -> dict[str, Any]:
        try:
            self.connectors.close()
        except Exception:
            pass
        return {"ok": True}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis Python sidecar")
    parser.add_argument("--home", default=None)
    parser.add_argument("--ping", action="store_true")
    args = parser.parse_args(argv)
    if args.ping:
        disp = Dispatcher(args.home)
        print(json.dumps(disp.ping({})))
        return 0
    server: BridgeServer | None = None

    def emit(event: str, data: Any) -> None:
        # All services keep this emitter; it forwards once the server exists.
        if server is not None:
            server.broadcast(event, data)

    disp = Dispatcher(args.home, emit=emit)
    server = BridgeServer(disp.dispatch, workers=8)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
