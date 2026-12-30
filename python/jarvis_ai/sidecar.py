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
from .automation.service import (
    BROWSER_OPS, DESKTOP_OPS, DESKTOP_OP_FEATURES, FILE_OPS, FILE_OP_FEATURES, OFFICE_APPS,
    OP_FEATURES, TERMINAL_OPS, WEB_OPS, ActionError, AutomationService, platform_summary,
)
from .bridge import BridgeError, BridgeServer
from .config import ConfigStore, jarvis_home
from .control import VIEWS, ControlError, normalize_view, sandbox_status, view_list
from .connectors.base import ConnectorError, ConnectorStatus
from .connectors.catalog import ConnectorRegistry
from .connectors.secrets import SecretStoreError
from .features import FeatureError, FeatureStore
from .fixes_store import FixError, delete_fix, find_fixes, load_fixes, record_fix
from .hardware import HardwareError, HardwareService
from .holo import HoloError, HoloStore
from .local_api import LocalApiError, LocalApiServer
from .mcp import McpError, McpManager
from .migrations import DATA_VERSION, MigrationError, run_migrations
from .plugins import (
    PluginActionError, create_plugin, get_plugin, install_plugin, list_plugins, rollback_plugin,
    run_plugin, sdk_docs, test_plugin,
)
from .privacy import ConsentStore, PrivacyError
from .providers import ProviderError, ProviderService
from .benchmark import GOAL_RATE, BenchmarkError, BenchmarkRunner
from .briefing import BriefingService
from .business import BusinessStore
from .documents import extract_fields, fill_form, read_pdf
from .guard import GuardError, PrivacyGuard
from .health import scan as health_scan
from .inbox import InboxService
from .lock import LockError, LockStore
from .meetings import MeetingStore
from .phone import PhoneCompanion
from .plan import dry_run as plan_dry_run
from .scheduler import SchedulerService
from .usage_report import TaskMetricStore, report as usage_report
from .skills_store import (
    SkillError, delete_skill, get_skill, load_skills, record_skill, validate_name, validate_site,
)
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
        self.providers = ProviderService(self.store, transport=transport, emit=self.emit, features=lambda fid: self._features().is_enabled(fid))

        def openai_keys() -> list[str]:
            for p in self.providers.config.get("providers", []):
                if p.get("id") == "openai":
                    return [str(k.get("value") or "") for k in p.get("keys") or [] if str(k.get("value") or "")]
            return []

        def openai_key() -> str | None:
            keys = openai_keys()
            return keys[0] if keys else None

        # H6 privacy guard and H7 app lock.
        self.guard = PrivacyGuard(self.home, emit=self.emit, features=lambda fid: self._features().is_enabled(fid))
        self.lock = LockStore(self.home)
        self.automation = AutomationService(
            self.home, emit=self.emit,
            guard=self.guard,
            features=lambda fid: self._features().is_enabled(fid),
            api_lookup=lambda host, hint: self._api_lookup(host, hint),
            skill_lookup=lambda host, name: self._skill_lookup(host, name),
            vision_lookup=self._vision_available,
            action_hook=self._on_automation_action,
            web_transport=transport,
        )
        self._capture: dict[str, Any] | None = None
        self.mcp = McpManager(self.home)
        self.holo = HoloStore()
        # I1/I2: hardware reader, alert rules and the optional monitor thread.
        self.hardware = HardwareService(self.home, features=lambda fid: self._features().is_enabled(fid), emit=self.emit)
        # J4 privacy consent record; J6 benchmark runner is created on first use.
        self.privacy = ConsentStore(self.home)
        self._benchmark_runner: BenchmarkRunner | None = None
        self._api: LocalApiServer | None = None
        self._local_speech: Any = None
        self.voice = VoiceService(openai_key, self.home, transport=transport, keys_getter=openai_keys, features=lambda fid: self._features().is_enabled(fid))
        self.connectors = ConnectorRegistry(
            self.automation, self.voice, self.home, emit=self.emit, transport=transport,
            vault=self.vault, use_vault=lambda: self._features().is_enabled("H5"),
            features=lambda fid: self._features().is_enabled(fid),
        )
        # K3-K12: plan, scheduler, briefing, inbox, business, meetings, phone, health, usage.
        self.scheduler = SchedulerService(self.home, emit=self.emit)
        self.business = BusinessStore(self.home)
        self.meetings = MeetingStore(self.home)
        self.inbox = InboxService(self.connectors, self.home)
        self.phone = PhoneCompanion(self.home)
        self.task_metrics = TaskMetricStore(self.home)
        self._briefing: BriefingService | None = None
        self.started_at = time.time()
        self._routes = {
            "ping": self.ping, "system.info": self.info,
            "providers.get": self.providers_get, "providers.configure": self.providers_configure,
            "providers.add_key": self.providers_add_key, "providers.remove_key": self.providers_remove_key,
            "providers.introspect": self.providers_introspect, "providers.quota": self.providers_quota,
            "providers.chat": self.providers_chat, "ai.chat": self.providers_chat,
            # D2 per-key limits, D4 routing, C6 web research.
            "providers.set_key_limits": self.providers_set_key_limits, "providers.set_routing": self.providers_set_routing,
            "web.search": self.web_search, "web.fetch": self.web_fetch,
            "automation.execute": self.automation_execute, "automation.verify": self.automation_verify,
            "automation.two_factor": self.automation_two_factor,
            "automation.capabilities": self.automation_capabilities,
            "automation.stop": self.automation_stop, "automation.resume": self.automation_resume,
            "automation.status": self.automation_status, "ai.vision": self.ai_vision,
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
            "voice.transcribe": self.voice_transcribe, "voice.preferences": self.voice_preferences,
            "voice.listen_local": self.voice_listen_local,
            "sound.list": self.sound_list,
            "holo.show": self.holo_show, "holo.list": self.holo_list,
            "ui.views": self.ui_views, "ui.open": self.ui_open, "sandbox.status": self.sandbox_status_route,
            "hardware.status": self.hardware_status, "hardware.rules": self.hardware_rules,
            "hardware.monitor": self.hardware_monitor,
            # J4 consent record, J6 benchmark harness.
            "privacy.status": self.privacy_status, "privacy.accept": self.privacy_accept, "privacy.withdraw": self.privacy_withdraw,
            "benchmark.run": self.benchmark_run, "benchmark.list": self.benchmark_list,
            # K3-K12 new features: dry run, scheduler, briefing, inbox, business, documents, meetings, phone, health, usage.
            "plan.dry_run": self.k_plan_dry_run,
            "scheduler.list": self.k_scheduler_list, "scheduler.save_job": self.k_scheduler_save_job,
            "scheduler.delete_job": self.k_scheduler_delete_job, "scheduler.save_trigger": self.k_scheduler_save_trigger,
            "scheduler.delete_trigger": self.k_scheduler_delete_trigger, "scheduler.start": self.k_scheduler_start,
            "scheduler.stop": self.k_scheduler_stop, "scheduler.status": self.k_scheduler_status,
            "briefing.get": self.k_briefing_get,
            "inbox.list": self.k_inbox_list, "inbox.draft": self.k_inbox_draft, "inbox.drafts": self.k_inbox_drafts,
            "inbox.send_draft": self.k_inbox_send_draft,
            "business.list": self.k_business_list, "business.save": self.k_business_save,
            "business.delete": self.k_business_delete, "business.follow_ups": self.k_business_follow_ups,
            "business.summary": self.k_business_summary,
            "documents.read": self.k_documents_read, "documents.extract": self.k_documents_extract,
            "documents.fill_form": self.k_documents_fill_form,
            "meetings.list": self.k_meetings_list, "meetings.get": self.k_meetings_get,
            "meetings.save": self.k_meetings_save, "meetings.delete": self.k_meetings_delete,
            "meetings.actions": self.k_meetings_actions, "meetings.action_done": self.k_meetings_action_done,
            "phone.start": self.k_phone_start, "phone.stop": self.k_phone_stop, "phone.status": self.k_phone_status,
            "phone.inbox": self.k_phone_inbox, "phone.ack": self.k_phone_ack,
            "health.scan": self.k_health_scan,
            "usage.report": self.k_usage_report, "usage.record_task": self.k_usage_record_task,
            # H6 privacy guard and H7 app lock.
            "guard.rules": self.h_guard_rules, "guard.status": self.h_guard_status, "guard.mic": self.h_guard_mic,
            "lock.status": self.h_lock_status, "lock.setup": self.h_lock_setup, "lock.unlock": self.h_lock_unlock,
            "lock.change": self.h_lock_change, "lock.recover": self.h_lock_recover, "lock.disable": self.h_lock_disable,
            "lock.enable": self.h_lock_enable,
            "features.get": self.features_get, "features.set": self.features_set,
            "vault.status": self.vault_status,
            "tools.list": self.tools_list,
            "migrations.status": lambda p: {"state": self.migration_state, "error": self.migration_error},
            "system.shutdown": self.shutdown,
            # E2 skills, E3 capture, E4 fixes, E5 plugins, E6 MCP and local API.
            "skills.list": self.skills_list, "skills.get": self.skills_get, "skills.record": self.skills_record,
            "skills.delete": self.skills_delete,
            "skills.capture_start": self.skills_capture_start, "skills.capture_stop": self.skills_capture_stop,
            "skills.capture_status": self.skills_capture_status,
            "fixes.list": self.fixes_list, "fixes.find": self.fixes_find, "fixes.record": self.fixes_record,
            "fixes.delete": self.fixes_delete,
            "plugins.list": self.plugins_list, "plugins.get": self.plugins_get, "plugins.create": self.plugins_create,
            "plugins.test": self.plugins_test, "plugins.install": self.plugins_install, "plugins.rollback": self.plugins_rollback,
            "plugins.run": self.plugins_run, "plugins.sdk": self.plugins_sdk,
            "mcp.servers": self.mcp_servers, "mcp.configure": self.mcp_configure, "mcp.tools": self.mcp_tools,
            "mcp.call": self.mcp_call, "mcp.disconnect": self.mcp_disconnect,
            "api.start": self.api_start, "api.stop": self.api_stop, "api.status": self.api_status,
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
        except (SkillError, FixError, PluginActionError, McpError, LocalApiError) as exc:
            raise BridgeError(exc.code, exc.message) from exc
        except (HoloError, ControlError, HardwareError, PrivacyError, BenchmarkError) as exc:
            raise BridgeError("bad_request", str(exc)) from exc
        except (GuardError, LockError) as exc:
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

    def providers_set_key_limits(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("D2", "per-key limits")
        limits = p.get("limits") if isinstance(p.get("limits"), dict) else None
        if limits is None and p.get("limits") not in (None, {}):
            raise BridgeError("bad_request", "limits must be an object with rpm, rpd, tpm, requests or tokens.")
        config = self.providers.set_key_limits(self._str(p, "provider_id"), self._str(p, "key_id"), limits)
        return {"config": config, "quota": self.providers.quota()}

    def providers_set_routing(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("D4", "model difficulty and role routing")
        patch = p.get("routing") if isinstance(p.get("routing"), dict) else {}
        config = self.providers.set_routing(patch)
        return {"config": config, "routing": self.providers.config.get("routing", {})}

    # ---------- C6 web research ----------
    def web_search(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.automation.execute("web.search", p)

    def web_fetch(self, p: dict[str, Any]) -> dict[str, Any]:
        return self.automation.execute("web.fetch", p)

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

    # A8: the one global stop control. Routes only; never listed as a model tool.
    def automation_stop(self, _p: dict[str, Any]) -> dict[str, Any]:
        if not self._features().is_enabled("A8"):
            raise BridgeError("feature_disabled", "The A8 feature switch is off.")
        return self.automation.stop()

    def automation_resume(self, _p: dict[str, Any]) -> dict[str, Any]:
        if not self._features().is_enabled("A8"):
            raise BridgeError("feature_disabled", "The A8 feature switch is off.")
        return self.automation.resume()

    def automation_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        if not self._features().is_enabled("A8"):
            raise BridgeError("feature_disabled", "The A8 feature switch is off.")
        return self.automation.stop_status()

    # A2: send a note plus one image to a vision-capable model.
    def _vision_available(self) -> bool:
        try:
            return bool(self.providers.candidates({"needs": {"vision": True}, "purpose": "vision"}))
        except Exception:
            return False

    def ai_vision(self, p: dict[str, Any]) -> dict[str, Any]:
        import base64
        import binascii

        if not self._features().is_enabled("A2"):
            raise BridgeError("feature_disabled", "The A2 feature switch is off.")
        prompt = p.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise BridgeError("bad_request", "prompt must be text of 1 to 4000 characters.")
        from .automation.images import ImageError, SUPPORTED_MIMES, mime_for_path

        image_path = p.get("image_path") or p.get("path")
        image_b64 = p.get("image_base64")
        mime = str(p.get("mime") or "").strip().lower()
        raw = b""
        try:
            if p.get("capture") or (not image_path and not image_b64):
                raw = self.automation.screen_png()
                mime = "image/png"
            elif image_path:
                path = Path(str(image_path)).expanduser()
                if not path.is_file():
                    raise BridgeError("not_found", f"Image not found: {path.name}")
                if path.stat().st_size > 8_000_000:
                    raise BridgeError("too_large", "The image is larger than 8 MB.")
                raw = path.read_bytes()
                if mime not in SUPPORTED_MIMES:
                    mime = mime_for_path(path)
            else:
                if mime not in SUPPORTED_MIMES:
                    raise BridgeError("bad_request", "mime must be image/png, image/jpeg, image/webp or image/gif.")
                if not isinstance(image_b64, str) or len(image_b64) > 12_000_000:
                    raise BridgeError("bad_request", "image_base64 is missing or too large.")
                try:
                    raw = base64.b64decode(image_b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise BridgeError("bad_request", "image_base64 is not valid base64.") from exc
        except ImageError as exc:
            raise BridgeError("bad_request", str(exc)) from exc
        except ActionError as exc:
            raise BridgeError(exc.code, exc.message) from exc
        except OSError as exc:
            raise BridgeError("read_failed", f"The image could not be read: {type(exc).__name__}") from exc
        if not raw:
            raise BridgeError("bad_request", "The image is empty.")
        if len(raw) > 8_000_000:
            raise BridgeError("too_large", "The image is larger than 8 MB.")
        encoded = base64.b64encode(raw).decode("ascii")
        messages = [{"role": "user", "content": prompt.strip(), "images": [{"mime": mime, "data": encoded}]}]
        try:
            max_tokens = int(p.get("max_tokens") or 1024)
        except (TypeError, ValueError) as exc:
            raise BridgeError("bad_request", "max_tokens must be an integer.") from exc
        params: dict[str, Any] = {
            "messages": messages, "needs": {"vision": True}, "purpose": str(p.get("purpose") or "vision"),
            "max_tokens": max_tokens,
        }
        for key in ("model", "provider_id", "temperature", "timeout"):
            if p.get(key) is not None:
                params[key] = p[key]
        response = self.providers.chat(params)
        return {
            "ok": True, "content": response.get("content", ""), "provider_id": response.get("provider_id"),
            "provider": response.get("provider"), "model": response.get("model"), "usage": response.get("usage"),
            "latency_ms": response.get("latency_ms"), "image_mime": mime, "image_bytes": len(raw),
        }

    # ---------- E2/E3 skills and capture ----------
    def _require(self, feature_id: str, label: str) -> None:
        if not self._features().is_enabled(feature_id):
            raise BridgeError("feature_disabled", f"The {feature_id} feature switch is off ({label}).")

    @staticmethod
    def _skill_summary(item: dict[str, Any]) -> dict[str, Any]:
        steps = item.get("steps")
        return {
            "id": str(item.get("id") or ""), "name": str(item.get("name") or ""),
            "site": str(item.get("site") or ""), "goal": str(item.get("goal") or ""),
            "source": str(item.get("source") or "manual"), "steps": len(steps) if isinstance(steps, list) else 0,
            "created_at": str(item.get("created_at") or ""), "updated_at": str(item.get("updated_at") or ""),
        }

    def _known_skill_method(self, method: str) -> bool:
        """A skill may name only actions the sidecar can run now, never skill.run."""
        features = self._features()
        prefix, _, rest = str(method or "").partition(".")
        if not rest:
            return False
        if prefix == "browser":
            if rest not in BROWSER_OPS:
                return False
            feature = OP_FEATURES.get(rest)
            return not feature or features.is_enabled(feature)
        if prefix == "desktop":
            if rest not in DESKTOP_OPS:
                return False
            feature = DESKTOP_OP_FEATURES.get(rest)
            return not feature or features.is_enabled(feature)
        if prefix == "terminal":
            return rest in TERMINAL_OPS and features.is_enabled("A4")
        if prefix == "file":
            return rest in FILE_OPS and features.is_enabled(FILE_OP_FEATURES.get(rest, "A5"))
        if prefix == "office":
            return rest in OFFICE_APPS and features.is_enabled("A7")
        if prefix == "connector":
            cid, _, action = rest.rpartition(".")
            return bool(cid and action) and action in self.connectors.actions().get(cid, [])
        if prefix == "ai":
            return rest == "vision" and features.is_enabled("A2")
        if prefix == "web":
            return rest in WEB_OPS and features.is_enabled("C6")
        if prefix == "memory":
            return rest in ("remember", "forget")
        if prefix == "ui":
            return rest == "open" and features.is_enabled("F4")
        if prefix == "holo":
            return rest == "show" and features.is_enabled("F3")
        if prefix == "hardware":
            return rest == "status" and features.is_enabled("I2")
        return False

    def skills_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E2", "saved skills")
        items = [self._skill_summary(s) for s in load_skills(self.home)]
        return {"ok": True, "method": "skills.list", "skills": items, "count": len(items)}

    def skills_get(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E2", "saved skills")
        item = get_skill(self.home, self._str(p, "name"))
        if item is None:
            raise BridgeError("not_found", f"No skill named '{p.get('name')}' was found.")
        return {"ok": True, "method": "skills.get", "skill": item}

    def skills_record(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E2", "saved skills")
        source = str(p.get("source") or "manual")
        if source not in ("manual", "agent", "capture"):
            source = "manual"
        item = record_skill(
            self.home, p.get("name"), p.get("steps"), site=p.get("site"), goal=p.get("goal"),
            source=source, overwrite=bool(p.get("overwrite", False)), validate_method=self._known_skill_method,
        )
        return {"ok": True, "method": "skills.record", "skill": item}

    def skills_delete(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E2", "saved skills")
        removed = delete_skill(self.home, self._str(p, "name"))
        if removed is None:
            raise BridgeError("not_found", f"No skill named '{p.get('name')}' was found.")
        return {"ok": True, "method": "skills.delete", "deleted": self._skill_summary(removed)}

    # E3: teach by demonstration. The hook sees each successful action; only
    # state-changing steps are kept, and a browser tab id becomes "$tab".
    _CAPTURE_SKIP_BROWSER = {
        "read", "diagnose", "verify", "extract_table", "extract_list", "extract_paginated", "locate", "target_plan",
        "list_tabs", "history", "bookmarks", "network", "screenshot", "watch_list", "parallel", "tab_group",
        "release_tab",
    }
    _CAPTURE_SKIP_DESKTOP = {"screenshot", "observe", "list_windows", "uia_tree", "dialogs"}
    _CAPTURE_SKIP_TERMINAL = {"read", "list"}
    _CAPTURE_SKIP_FILE = {"read", "list", "search"}

    def _capture_allowed(self, method: str) -> bool:
        prefix, _, op = method.partition(".")
        if prefix == "browser":
            return op in BROWSER_OPS and op not in self._CAPTURE_SKIP_BROWSER and self._known_skill_method(method)
        if prefix == "desktop":
            return op in DESKTOP_OPS and op not in self._CAPTURE_SKIP_DESKTOP and self._known_skill_method(method)
        if prefix == "terminal":
            return op in TERMINAL_OPS and op not in self._CAPTURE_SKIP_TERMINAL and self._known_skill_method(method)
        if prefix == "file":
            return op in FILE_OPS and op not in self._CAPTURE_SKIP_FILE and self._known_skill_method(method)
        if prefix == "office":
            return self._known_skill_method(method)
        return False

    def _on_automation_action(self, method: str, args: dict[str, Any], result: dict[str, Any]) -> None:
        if self._capture is None or len(self._capture["steps"]) >= 40:
            return
        if not self._features().is_enabled("E3") or not isinstance(result, dict) or result.get("ok") is False:
            return
        clean_method = str(method or "").strip().lower()
        if not self._capture_allowed(clean_method):
            return
        raw = args if isinstance(args, dict) else {}
        clean_args = {k: v for k, v in raw.items() if k not in ("worker", "profile", "headless", "expected_hwnd", "rhythm")}
        target = ""
        if clean_method.startswith("browser."):
            if "tab_id" in clean_args:
                clean_args["tab_id"] = "$tab"
            target = str(clean_args.get("name") or clean_args.get("url") or clean_args.get("title") or "")
        elif clean_method.startswith("desktop."):
            if clean_args.get("x") is not None and clean_args.get("y") is not None:
                target = f"{clean_args.get('x')},{clean_args.get('y')}"
            target = target or str(clean_args.get("name") or clean_args.get("window_title_contains") or clean_args.get("title_contains") or clean_args.get("path") or "")
        elif clean_method.startswith("office."):
            target = str(clean_args.get("action") or clean_args.get("name") or "")
        else:
            target = str(clean_args.get("path") or clean_args.get("command") or clean_args.get("name") or clean_args.get("source") or "")
        self._capture["steps"].append({
            "method": clean_method, "target": target[:300], "args": clean_args, "expect": {}, "risk": "",
        })

    def _require_capture(self) -> None:
        self._require("E3", "teach by demonstration")
        self._require("E2", "saved skills")

    def skills_capture_start(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require_capture()
        if self._capture is not None:
            raise BridgeError("bad_request", "A capture is already running. Stop it before starting another.")
        name = validate_name(p.get("name"))
        site = validate_site(p.get("site"))
        goal = str(p.get("goal") or "").strip()[:1000]
        self._capture = {"name": name, "site": site, "goal": goal, "steps": []}
        self.emit("skills.capture", {"active": True, "name": name, "site": site})
        return {"ok": True, "method": "skills.capture_start", "active": True, "name": name, "site": site, "steps": 0}

    def skills_capture_stop(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require_capture()
        state = self._capture
        self._capture = None
        if state is None:
            raise BridgeError("bad_request", "No capture is running.")
        if not state["steps"]:
            self.emit("skills.capture", {"active": False, "name": state["name"], "saved": False})
            raise BridgeError("bad_request", "No steps were recorded. Run some actions while capture is on, then stop it.")
        item = record_skill(
            self.home, state["name"], state["steps"], site=state["site"], goal=state["goal"],
            source="capture", overwrite=True, validate_method=self._known_skill_method,
        )
        self.emit("skills.capture", {"active": False, "name": state["name"], "saved": True})
        return {"ok": True, "method": "skills.capture_stop", "skill": item, "steps": len(state["steps"])}

    def skills_capture_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require_capture()
        state = self._capture
        return {
            "ok": True, "active": state is not None,
            "name": state["name"] if state else "", "site": state["site"] if state else "",
            "steps": len(state["steps"]) if state else 0,
        }

    # ---------- E4 fix knowledge ----------
    def fixes_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E4", "fix knowledge")
        items = load_fixes(self.home)
        return {"ok": True, "method": "fixes.list", "fixes": items, "count": len(items)}

    def fixes_find(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E4", "fix knowledge")
        items = find_fixes(self.home, self._str(p, "method"), p.get("target"))
        return {"ok": True, "method": "fixes.find", "fixes": items, "count": len(items)}

    def fixes_record(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E4", "fix knowledge")
        item = record_fix(
            self.home, p.get("method"), p.get("target"), p.get("failed_methods"), p.get("fix_method"),
            notes=str(p.get("notes") or ""), details=str(p.get("details") or ""),
        )
        return {"ok": True, "method": "fixes.record", "fix": item}

    def fixes_delete(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E4", "fix knowledge")
        removed = delete_fix(self.home, self._str(p, "id"))
        if removed is None:
            raise BridgeError("not_found", f"No fix with id '{p.get('id')}' was found.")
        return {"ok": True, "method": "fixes.delete", "deleted": removed}

    # ---------- E5 plugins ----------
    def plugins_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return list_plugins(self.home)

    def plugins_get(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return get_plugin(self.home, self._str(p, "name"))

    def plugins_create(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return create_plugin(self.home, p.get("name"), p.get("code"), p.get("description") or "", p.get("version"))

    def plugins_test(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return test_plugin(self.home, self._str(p, "name"), p.get("args") or {}, p.get("timeout_s"))

    def plugins_install(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return install_plugin(self.home, self._str(p, "name"))

    def plugins_rollback(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return rollback_plugin(self.home, self._str(p, "name"))

    def plugins_run(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return run_plugin(self.home, self._str(p, "name"), p.get("args") or {}, p.get("timeout_s"))

    def plugins_sdk(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E5", "plugins")
        return sdk_docs()

    # ---------- E6 MCP client ----------
    def mcp_servers(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        return {"ok": True, "method": "mcp.servers", "servers": self.mcp.servers()}

    def mcp_configure(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        return {"ok": True, "method": "mcp.configure", "servers": self.mcp.configure(p.get("servers"))}

    def mcp_tools(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        return {"ok": True, "method": "mcp.tools", "server": self._str(p, "server"), "tools": self.mcp.tools(p.get("server"))}

    def mcp_call(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        result = self.mcp.call(p.get("server"), p.get("tool"), p.get("arguments"))
        return {"ok": True, "method": "mcp.call", "server": str(p.get("server") or "").strip().lower(), "tool": str(p.get("tool") or ""), **result}

    def mcp_disconnect(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        return {"ok": True, "method": "mcp.disconnect", "servers": self.mcp.disconnect(p.get("server"))}

    # ---------- E6 local authenticated API ----------
    def _api_skill_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E2", "saved skills")
        items = [self._skill_summary(s) for s in load_skills(self.home)]
        return {"ok": True, "skills": items, "count": len(items)}

    def _api_fix_list(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E4", "fix knowledge")
        if p.get("method"):
            items = find_fixes(self.home, str(p.get("method")), p.get("target"))
        else:
            items = load_fixes(self.home)
        return {"ok": True, "fixes": items, "count": len(items)}

    def _api_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        snapshot = self._features().load()
        stopped = False
        if snapshot.get("A8"):
            try:
                stopped = bool(self.automation.stop_status().get("stopped"))
            except Exception:
                stopped = False
        return {
            "ok": True, "version": __version__, "protocol": PROTOCOL_VERSION, "home": str(self.home),
            "enabled_features": sum(1 for value in snapshot.values() if value),
            "stopped": stopped, "automation": platform_summary(),
        }

    def _api_chat(self, p: dict[str, Any]) -> dict[str, Any]:
        message = p.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > 8000:
            raise BridgeError("bad_request", "message must be text of 1 to 8000 characters.")
        request: dict[str, Any] = {"messages": [{"role": "user", "content": message.strip()}]}
        for key in ("model", "provider_id", "purpose", "purpose", "temperature", "max_tokens"):
            if p.get(key) is not None:
                request[key] = p[key]
        response = self.providers.chat(request)
        return {"ok": True, **{k: v for k, v in response.items() if k != "ok"}}

    def _api_stop(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("A8", "global stop")
        return self.automation.stop()

    def _api_resume(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("A8", "global stop")
        return self.automation.resume()

    def _api_routes(self) -> dict[tuple[str, str], Any]:
        return {
            ("GET", "/health"): lambda _p: {"ok": True, "status": "ok"},
            ("GET", "/v1/status"): self._api_status,
            ("GET", "/v1/skills"): self._api_skill_list,
            ("POST", "/v1/skills"): self.skills_record,
            ("GET", "/v1/fixes"): self._api_fix_list,
            ("POST", "/v1/chat"): self._api_chat,
            ("POST", "/v1/stop"): self._api_stop,
            ("POST", "/v1/resume"): self._api_resume,
        }

    def api_start(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        if self._api is None:
            self._api = LocalApiServer(
                self.home, self._api_routes(), port=p.get("port") if p.get("port") is not None else 0,
            )
        status = self._api.start()
        self.emit("api.status", {"running": status.get("running"), "port": status.get("port")})
        return {**status, "method": "api.start"}

    def api_stop(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        if self._api is None:
            return {"ok": True, "method": "api.stop", "running": False, "host": "127.0.0.1", "port": 0, "token_path": ""}
        status = self._api.stop()
        return {**status, "method": "api.stop"}

    def api_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("E6", "MCP and local API")
        if self._api is None:
            return {"ok": True, "method": "api.status", "running": False, "host": "127.0.0.1", "port": 0, "token_path": ""}
        return {**self._api.status(), "method": "api.status"}

    # ---------- F1 voice, F2 sounds, F3 holo windows, F4 Control Center ----------
    def voice_transcribe(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("F1", "voice input and speech")
        return self.voice.transcribe(p.get("path"), p.get("language"), p.get("prompt"))

    def voice_listen_local(self, p: dict[str, Any]) -> dict[str, Any]:
        """K14: one short request recognised on this PC by the built-in Windows recognizer."""
        self._require("K14", "local Windows speech recognition")
        from .local_speech import LocalSpeech, LocalSpeechError

        if self._local_speech is None:
            self._local_speech = LocalSpeech()
        try:
            out = self._local_speech.listen(
                seconds=p.get("seconds", 8.0), commands=p.get("commands"), culture=p.get("culture") or "en-US",
                end_silence_ms=p.get("end_silence_ms", 430), min_confidence=p.get("min_confidence", 0.65),
            )
        except LocalSpeechError as exc:
            raise BridgeError(exc.code, exc.message) from exc
        return {**out, "method": "voice.listen_local"}

    def voice_preferences(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("F1", "voice input and speech")
        patch = p.get("patch")
        prefs = self.voice.set_preferences(patch) if patch is not None else self.voice.preferences()
        return {"ok": True, "preferences": prefs, "status": self.voice.status()}

    def sound_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("F2", "HUD sounds")
        from .audio_fx import ensure_sounds

        sounds = ensure_sounds(self.home)
        return {"ok": True, "sounds": sounds, "count": len(sounds)}

    def holo_show(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("F3", "holo windows")
        raw = p.get("panel") if isinstance(p.get("panel"), dict) else {
            key: p[key] for key in ("title", "summary", "points", "kind", "source") if key in p
        }
        panel = self.holo.show(raw)
        self.emit("holo.show", panel)
        return {"ok": True, "method": "holo.show", "panel": panel}

    def holo_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("F3", "holo windows")
        return {"ok": True, "panels": self.holo.list()}

    def ui_views(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("F4", "Control Center")
        return {"ok": True, "views": view_list()}

    def ui_open(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("F4", "Control Center")
        view = normalize_view(p.get("view"))
        title = VIEWS[view]["title"]
        self.emit("ui.open", {"view": view, "title": title})
        return {"ok": True, "method": "ui.open", "view": view, "title": title}

    def sandbox_status_route(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("F4", "Control Center")
        return {"ok": True, **sandbox_status()}

    # ---------- I1 hardware monitor, I2 rule alerts ----------
    def hardware_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("I1", "hardware monitor")
        return self.hardware.status()

    def hardware_rules(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("I2", "hardware alerts")
        if "patch" in p and p.get("patch") is not None:
            rules = self.hardware.rules_set(p.get("patch"))
        else:
            rules = self.hardware.rules_get()
        return {"ok": True, "rules": rules}

    def hardware_monitor(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("I1", "hardware monitor")
        enabled = p.get("enabled")
        if not isinstance(enabled, bool):
            raise BridgeError("bad_request", "Parameter 'enabled' must be true or false.")
        if enabled:
            self._require("I2", "hardware alerts")
            state = self.hardware.start_monitor(p.get("interval_s"))
        else:
            state = self.hardware.stop_monitor()
        return {"ok": True, "monitor": state}

    # ---------- J4 privacy consent, J6 benchmark ----------
    def privacy_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, **self.privacy.status(), "enabled": self._features().is_enabled("J4")}

    def privacy_accept(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("J4", "privacy consent")
        name = p.get("name") if isinstance(p.get("name"), str) else ""
        return {"ok": True, **self.privacy.accept(name)}

    def privacy_withdraw(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("J4", "privacy consent")
        return {"ok": True, **self.privacy.withdraw()}

    def _benchmark(self) -> BenchmarkRunner:
        if self._benchmark_runner is None:
            self._benchmark_runner = BenchmarkRunner(self.dispatch, home=self.home)
        return self._benchmark_runner

    def benchmark_run(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("J6", "benchmark")
        return self._benchmark().run()

    def benchmark_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("J6", "benchmark")
        runs = self._benchmark().history()
        return {"ok": True, "runs": runs, "count": len(runs), "goal_rate": GOAL_RATE}

    # ---------- K3 dry run, K4 scheduler, K5 briefing, K6 inbox ----------
    def k_plan_dry_run(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K3", "dry-run plan")
        return plan_dry_run(p.get("goal"), p.get("actions"), self._known_tool_names(), p.get("delegations"))

    def _known_tool_names(self) -> set[str]:
        names: set[str] = set()
        for value in self.tools_list({}).values():
            if isinstance(value, list):
                names.update(str(v) for v in value)
            elif isinstance(value, dict):
                for inner in value.values():
                    if isinstance(inner, list):
                        names.update(str(v) for v in inner)
        return names

    def k_scheduler_list(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.list()

    def k_scheduler_save_job(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.save_job(p.get("job") if isinstance(p.get("job"), dict) else p)

    def k_scheduler_delete_job(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.delete_job(p.get("id") or p.get("job_id"))

    def k_scheduler_save_trigger(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.save_trigger(p.get("trigger") if isinstance(p.get("trigger"), dict) else p)

    def k_scheduler_delete_trigger(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.delete_trigger(p.get("id") or p.get("trigger_id"))

    def k_scheduler_start(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.start(p.get("interval_s") or 15.0)

    def k_scheduler_stop(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.stop()

    def k_scheduler_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K4", "scheduler and triggers")
        return self.scheduler.status()

    def k_briefing_get(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K5", "daily briefing and end-of-day report")
        if self._briefing is None:
            self._briefing = BriefingService(self.dispatch)
        return self._briefing.get(str(p.get("kind") or "morning"))

    def k_inbox_list(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K6", "unified inbox and draft replies")
        return self.inbox.list(p.get("connector"), p.get("limit") if p.get("limit") is not None else 20)

    def k_inbox_draft(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K6", "unified inbox and draft replies")
        return self.inbox.draft(p.get("draft") if isinstance(p.get("draft"), dict) else p)

    def k_inbox_drafts(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K6", "unified inbox and draft replies")
        return self.inbox.drafts()

    def k_inbox_send_draft(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K6", "unified inbox and draft replies")
        return self.inbox.send_draft(p.get("draft_id") or p.get("id"), p.get("confirm") is True)

    # ---------- K7 business, K8 documents, K9 meetings ----------
    def k_business_list(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K7", "business records")
        return self.business.list(p.get("kind"), p.get("status") or "", p.get("limit") if p.get("limit") is not None else 100)

    def k_business_save(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K7", "business records")
        return self.business.save(p.get("kind"), p.get("record") if isinstance(p.get("record"), dict) else p.get("data"))

    def k_business_delete(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K7", "business records")
        return self.business.delete(p.get("kind"), p.get("id") or p.get("record_id"))

    def k_business_follow_ups(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K7", "business records")
        return self.business.follow_ups(p.get("on"))

    def k_business_summary(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K7", "business records")
        return self.business.summary()

    def k_documents_read(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K8", "PDF reading, extraction and form filling")
        return read_pdf(p.get("path"), p.get("max_chars") if p.get("max_chars") is not None else 100000)

    def k_documents_extract(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K8", "PDF reading, extraction and form filling")
        text = p.get("text")
        if text is None and p.get("path"):
            text = read_pdf(p.get("path"), 500_000)["text"]
        return extract_fields(text, p.get("fields"))

    def k_documents_fill_form(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K8", "PDF reading, extraction and form filling")
        return fill_form(p.get("path"), p.get("values"), p.get("out_path"))

    def k_meetings_list(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K9", "meeting notes and action items")
        return self.meetings.list(p.get("limit") if p.get("limit") is not None else 50)

    def k_meetings_get(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K9", "meeting notes and action items")
        return self.meetings.get(p.get("id") or p.get("meeting_id"))

    def k_meetings_save(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K9", "meeting notes and action items")
        return self.meetings.save(p.get("meeting") if isinstance(p.get("meeting"), dict) else p)

    def k_meetings_delete(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K9", "meeting notes and action items")
        return self.meetings.delete(p.get("id") or p.get("meeting_id"))

    def k_meetings_actions(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K9", "meeting notes and action items")
        return self.meetings.actions(p.get("status") or "open")

    def k_meetings_action_done(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K9", "meeting notes and action items")
        return self.meetings.action_done(p.get("meeting_id") or p.get("id"), p.get("action_id"), p.get("done", True) is True)

    # ---------- K10 phone, K11 self-health, K12 usage report ----------
    def k_phone_start(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K10", "phone companion")
        return self.phone.start(p.get("port") if p.get("port") is not None else 8765, p.get("expose_lan", False))

    def k_phone_stop(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K10", "phone companion")
        return self.phone.stop()

    def k_phone_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K10", "phone companion")
        return self.phone.status()

    def k_phone_inbox(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K10", "phone companion")
        return self.phone.inbox()

    def k_phone_ack(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K10", "phone companion")
        return self.phone.ack(p.get("ids") if isinstance(p.get("ids"), list) else [])

    def k_health_scan(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K11", "self-health scan")
        return health_scan(self.dispatch, self.home)

    def k_usage_report(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("K12", "usage report")
        return usage_report(self.dispatch, self.home)

    def k_usage_record_task(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("K12", "usage report")
        return self.task_metrics.record(p.get("task") if isinstance(p.get("task"), dict) else p)

    # ---------- H6 privacy guard, H7 app lock ----------
    def h_guard_rules(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H6", "privacy guard")
        if "patch" in p and p.get("patch") is not None:
            rules = self.guard.set_rules(p.get("patch"))
        else:
            rules = self.guard.rules()
        return {"ok": True, "rules": rules}

    def h_guard_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("H6", "privacy guard")
        return self.guard.status()

    def h_guard_mic(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H6", "privacy guard")
        active = p.get("active")
        if not isinstance(active, bool):
            raise BridgeError("bad_request", "Parameter 'active' must be true or false.")
        return {"ok": True, "in_use": self.guard.set_mic(active, str(p.get("reason") or "voice input"))}

    def h_lock_status(self, _p: dict[str, Any]) -> dict[str, Any]:
        if not self._features().is_enabled("H7"):
            return {"ok": True, "configured": False, "enabled": False, "locked": False, "enabled_feature": False}
        return {"ok": True, **self.lock.status(), "enabled_feature": True}

    def h_lock_setup(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H7", "app lock")
        return self.lock.setup(p.get("password"), p.get("recovery_code"))

    def h_lock_unlock(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H7", "app lock")
        return self.lock.unlock(p.get("password"))

    def h_lock_change(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H7", "app lock")
        return self.lock.change(p.get("current"), p.get("new_password"))

    def h_lock_recover(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H7", "app lock")
        return self.lock.recover(p.get("recovery_code"), p.get("new_password"))

    def h_lock_disable(self, p: dict[str, Any]) -> dict[str, Any]:
        self._require("H7", "app lock")
        return self.lock.disable(p.get("password"))

    def h_lock_enable(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._require("H7", "app lock")
        return self.lock.enable()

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
        features = self._features()
        return {
            "browser": [f"browser.{op}" for op in BROWSER_OPS if op not in OP_FEATURES or features.is_enabled(OP_FEATURES[op])],
            "desktop": [f"desktop.{op}" for op in DESKTOP_OPS if op not in DESKTOP_OP_FEATURES or features.is_enabled(DESKTOP_OP_FEATURES[op])],
            "terminal": [f"terminal.{op}" for op in TERMINAL_OPS] if features.is_enabled("A4") else [],
            "file": [f"file.{op}" for op in FILE_OPS if features.is_enabled(FILE_OP_FEATURES[op])],
            "office": [f"office.{app}" for app in OFFICE_APPS] if features.is_enabled("A7") else [],
            "ai": ["ai.vision"] if features.is_enabled("A2") else [],
            "web": [f"web.{op}" for op in WEB_OPS] if features.is_enabled("C6") else [],
            "skills": ["skill.run", "skill.record", "skill.list"] if features.is_enabled("E2") else [],
            "connectors": {cid: [f"connector.{cid}.{action}" for action in actions] for cid, actions in self.connectors.actions().items()},
            "memory": ["memory.remember", "memory.forget"],
            "ui": (["ui.open"] if features.is_enabled("F4") else []) + (["holo.show"] if features.is_enabled("F3") else []),
            "hardware": ["hardware.status"] if features.is_enabled("I2") else [],
        }

    def shutdown(self, _p: dict[str, Any]) -> dict[str, Any]:
        self._capture = None
        try:
            self.scheduler.stop()
        except Exception:
            pass
        try:
            self.phone.stop()
        except Exception:
            pass
        try:
            self.hardware.close()
        except Exception:
            pass
        if self._api is not None:
            try:
                self._api.stop()
            except Exception:
                pass
        try:
            self.mcp.close()
        except Exception:
            pass
        try:
            self.automation.close()
        except Exception:
            pass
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
        # K4 event triggers see every real bridge event.
        try:
            disp.scheduler.observe_event(event, data)
        except Exception:
            pass

    disp = Dispatcher(args.home, emit=emit)
    if disp.dispatch("features.get", {})["features"].get("K4"):
        try:
            disp.scheduler.start()
        except Exception:
            pass
    server = BridgeServer(disp.dispatch, workers=8)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
