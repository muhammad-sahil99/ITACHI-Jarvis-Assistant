"""Group H (H1-H5) checks on the Python side: encrypted vault, migrations,
three-state verify results, the 2FA route and one-time code rules."""
import base64
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis_ai.automation.browser import BrowserError, normalize_two_factor_code
from jarvis_ai.automation.service import AutomationService
from jarvis_ai.config import ConfigStore
from jarvis_ai.connectors.catalog import ConnectorRegistry
from jarvis_ai.connectors.secrets import SecretStore
from jarvis_ai.features import FeatureStore
from jarvis_ai.migrations import run_migrations
from jarvis_ai.providers import HttpTransport, HttpResponse, ProviderService
from jarvis_ai.sidecar import Dispatcher
from jarvis_ai.vault import (
    Vault,
    VaultError,
    aead_decrypt,
    aead_encrypt,
    encrypt_existing_secrets,
    poly1305,
)


class VaultCryptoTests(unittest.TestCase):
    def test_rfc8439_aead_vector(self):
        key = bytes.fromhex("808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f")
        nonce = bytes.fromhex("070000004041424344454647")
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        plaintext = b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it."
        sealed = aead_encrypt(key, nonce, plaintext, aad)
        self.assertEqual(
            sealed[:-16].hex(),
            "d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d63dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b3692ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc3ff4def08e4b7a9de576d26586cec64b6116",
        )
        self.assertEqual(sealed[-16:].hex(), "1ae10b594f09e26a7e902ecbd0600691")
        self.assertEqual(aead_decrypt(key, nonce, sealed, aad), plaintext)
        tampered = sealed[:-1] + bytes([sealed[-1] ^ 1])
        with self.assertRaises(VaultError):
            aead_decrypt(key, nonce, tampered, aad)

    def test_rfc8439_poly1305_vector(self):
        key = bytes.fromhex("85d6be7857556d337f4452fe42d506a80103808afb0db2fd4abff6af4149f51b")
        tag = poly1305(key, b"Cryptographic Forum Research Group")
        self.assertEqual(tag.hex(), "a8061dc1305136c6c22b8baf0c0127a9")


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"JARVIS_VAULT_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_store_encrypts_on_disk_and_reloads(self):
        secret = "sk-vault-secret-value-123456"
        vault = Vault(self.home)
        vault.set("provider:openai:k1", secret)
        self.assertEqual(Vault(self.home).get("provider:openai:k1"), secret)
        self.assertEqual(vault.names(), ["provider:openai:k1"])
        for name in ("vault.json", "vault.key"):
            text = (self.home / name).read_text(encoding="utf-8")
            self.assertNotIn(secret, text)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE((self.home / name).stat().st_mode), 0o600)
        status = vault.status()
        self.assertTrue(status["exists"])
        self.assertTrue(status["encrypted"])
        self.assertEqual(status["entries"], 1)
        self.assertEqual(status["error"], "")
        self.assertEqual(status["key_protection"], "dpapi" if os.name == "nt" else "file")
        vault.delete("provider:openai:k1")
        self.assertIsNone(Vault(self.home).get("provider:openai:k1"))

    def test_tampered_vault_is_rejected_not_read(self):
        vault = Vault(self.home)
        vault.set("connector:slack", json.dumps({"token": "xoxb-secret-123456"}))
        raw = json.loads(vault.path.read_text(encoding="utf-8"))
        blob = bytearray(base64.b64decode(raw["data"]))
        blob[-1] ^= 1
        raw["data"] = base64.b64encode(bytes(blob)).decode("ascii")
        vault.path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(VaultError):
            Vault(self.home).get("connector:slack")
        status = Vault(self.home).status()
        self.assertEqual(status["entries"], 0)
        self.assertTrue(status["error"])

    def test_missing_vault_key_is_reported(self):
        vault = Vault(self.home)
        vault.set("a", "value-one")
        vault.key_path.unlink()
        with self.assertRaises(VaultError):
            Vault(self.home).get("a")

    def test_env_key_keeps_the_key_outside_the_disk(self):
        key = bytes(range(32))
        with mock.patch.dict(os.environ, {"JARVIS_VAULT_KEY": base64.b64encode(key).decode("ascii")}):
            vault = Vault(self.home)
            vault.set("provider:gemini:k1", "AIza-secret-value-123456")
            self.assertFalse(vault.key_path.exists())
            self.assertEqual(Vault(self.home).get("provider:gemini:k1"), "AIza-secret-value-123456")
            self.assertEqual(vault.key_protection(), "env-key")
        with mock.patch.dict(os.environ, {"JARVIS_VAULT_KEY": base64.b64encode(b"short").decode("ascii")}):
            with self.assertRaises(VaultError):
                Vault(self.home).get("provider:gemini:k1")


class VaultIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"JARVIS_VAULT_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _old_providers(self):
        raw = {
            "version": 1,
            "providers": [
                {"id": "openai", "type": "openai_compatible", "base_url": "https://api.openai.com/v1",
                 "models": ["gpt-4.1-mini"], "keys": [{"id": "k1", "value": "sk-provider-secret-123456", "label": "main"}]},
            ],
        }
        (self.home / "providers.json").write_text(json.dumps(raw), encoding="utf-8")
        return raw

    def test_move_existing_secrets_into_vault_once(self):
        self._old_providers()
        SecretStore(self.home / "connector-secrets.json").set("slack", {"token": "xoxb-legacy-secret-12345"})
        moved = encrypt_existing_secrets(self.home)
        self.assertEqual(moved, {"provider_keys": 1, "connectors": 1})
        prov_text = (self.home / "providers.json").read_text(encoding="utf-8")
        self.assertNotIn("sk-provider-secret-123456", prov_text)
        free = json.loads(prov_text)["providers"][0]["keys"][0]
        self.assertEqual(free["vault_ref"], "provider:openai:k1")
        self.assertEqual(free["hint"], "sk-...3456")
        self.assertNotIn("value", free)
        self.assertFalse((self.home / "connector-secrets.json").exists())
        vault = Vault(self.home)
        self.assertEqual(vault.get("provider:openai:k1"), "sk-provider-secret-123456")
        self.assertEqual(json.loads(vault.get("connector:slack")), {"token": "xoxb-legacy-secret-12345"})
        # A second run finds nothing left to move.
        self.assertEqual(encrypt_existing_secrets(self.home), {"provider_keys": 0, "connectors": 0})

    def test_config_store_saves_keys_into_vault_and_roundtrips(self):
        secret = "sk-live-secret-key-123456"
        vault = Vault(self.home)
        store = ConfigStore(self.home, vault=vault)
        svc = ProviderService(store)
        svc.add_key("openai", secret, "primary")
        prov_text = (self.home / "providers.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, prov_text)
        self.assertIn("vault_ref", prov_text)
        self.assertNotIn(secret, (self.home / "vault.json").read_text(encoding="utf-8"))
        self.assertNotIn(secret, json.dumps(svc.list_redacted()))
        # A fresh store reads the value back from the vault into memory only.
        fresh = ProviderService(ConfigStore(self.home, vault=Vault(self.home)))
        openai = next(p for p in fresh.config["providers"] if p["id"] == "openai")
        self.assertEqual(openai["keys"][0]["value"], secret)
        key_id = openai["keys"][0]["id"]
        fresh.remove_key("openai", key_id)
        self.assertIsNone(Vault(self.home).get(f"provider:openai:{key_id}"))
        # With the switch off, the old plaintext file form is used again.
        svc.add_key("openai", secret, "primary")
        off = ConfigStore(self.home, vault=Vault(self.home), encrypt_keys=False)
        off.save(svc.config)
        disk = json.loads((self.home / "providers.json").read_text(encoding="utf-8"))
        disk_key = next(p for p in disk["providers"] if p["id"] == "openai")["keys"][0]
        self.assertEqual(disk_key["value"], secret)
        self.assertNotIn("vault_ref", disk_key)

    def test_connector_secret_store_vault_mode(self):
        vault = Vault(self.home)
        store = SecretStore(self.home / "connector-secrets.json", vault=vault, use_vault=lambda: True)
        store.set("slack", {"token": "xoxb-token-123456"})
        self.assertFalse((self.home / "connector-secrets.json").exists())
        self.assertNotIn("xoxb-token-123456", (self.home / "vault.json").read_text(encoding="utf-8"))
        self.assertEqual(SecretStore(self.home / "connector-secrets.json", vault=Vault(self.home), use_vault=True).get("slack"), {"token": "xoxb-token-123456"})
        store.delete("slack")
        self.assertEqual(store.get("slack"), {})

    def test_migration_v2_moves_secrets_and_scrubs_backups(self):
        original = json.dumps(self._old_providers())
        SecretStore(self.home / "connector-secrets.json").set("slack", {"token": "xoxb-legacy-secret-12345"})
        (self.home / "data_version.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
        result = run_migrations(self.home)
        self.assertEqual(result["version"], 2)
        self.assertEqual([s["version"] for s in result["steps"]], [2])
        backup_name = result["steps"][0]["backup"]
        self.assertTrue(backup_name)
        self.assertNotIn("sk-provider-secret-123456", (self.home / "providers.json").read_text(encoding="utf-8"))
        vault = Vault(self.home)
        self.assertEqual(vault.get("provider:openai:k1"), "sk-provider-secret-123456")
        self.assertEqual(json.loads(vault.get("connector:slack")), {"token": "xoxb-legacy-secret-12345"})
        # No plaintext secret copy stays in any backup file or anywhere in the home except the encrypted vault.
        for path in self.home.rglob("*"):
            if path.is_file() and path.name not in ("vault.json", "vault.key"):
                text = path.read_text(encoding="utf-8", errors="ignore")
                self.assertNotIn("sk-provider-secret-123456", text, str(path))
                self.assertNotIn("xoxb-legacy-secret-12345", text, str(path))
        self.assertTrue(original)

    def test_migration_v2_keeps_plaintext_when_h5_is_off(self):
        self._old_providers()
        FeatureStore(self.home).set("H5", False)
        (self.home / "data_version.json").write_text(json.dumps({"version": 1}), encoding="utf-8")
        result = run_migrations(self.home)
        self.assertEqual(result["version"], 2)
        self.assertIn("sk-provider-secret-123456", (self.home / "providers.json").read_text(encoding="utf-8"))
        self.assertFalse((self.home / "vault.json").exists())


class FakeBrowserForVerify:
    def __init__(self, verified):
        self.verified = verified

    def verify(self, tab_id, expect):
        return {"verified": self.verified, "checks": [{"name": "title_contains", "ok": self.verified}]}


class TelegramTransport(HttpTransport):
    def request(self, method, url, headers=None, json_body=None, timeout=60.0):
        if url.endswith("/getMe"):
            payload = {"ok": True, "result": {"id": 1, "is_bot": True, "username": "jarvis_bot"}}
            return HttpResponse(200, {}, payload, json.dumps(payload))
        if url.endswith("/sendMessage"):
            payload = {"ok": True, "result": {"message_id": 7, "text": (json_body or {}).get("text", "")}}
            return HttpResponse(200, {}, payload, json.dumps(payload))
        return HttpResponse(500, {}, {"ok": False}, "{}")


class FakeAutomation:
    def close(self):
        pass


class VerifyStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"JARVIS_VAULT_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_automation_verify_reports_three_states(self):
        service = AutomationService(self.home)
        service._browsers["default"] = FakeBrowserForVerify(True)
        out = service.verify("browser", {"tab_id": "tab-1", "expect": {"title_contains": "Inbox"}})
        self.assertTrue(out["verified"])
        self.assertEqual(out["state"], "verified")
        service._browsers["default"] = FakeBrowserForVerify(False)
        out = service.verify("browser", {"tab_id": "tab-1", "expect": {"title_contains": "Inbox"}})
        self.assertFalse(out["verified"])
        self.assertEqual(out["state"], "failed")

    def test_connector_without_read_back_is_unknown(self):
        service = AutomationService(self.home)
        registry = ConnectorRegistry(service, None, self.home, transport=TelegramTransport())
        self.assertEqual(registry.connect("telegram", {"token": "123456:TEST-token"})["state"], "ready")
        sent = registry.act("telegram", "send_message", {"chat_id": "7", "text": "hello"})
        verdict = registry.verify("telegram", "send_message", {"chat_id": "7", "text": "hello"}, sent)
        self.assertFalse(verdict["verified"])
        self.assertEqual(verdict["state"], "unknown")

    def test_two_factor_code_rules_never_echo_the_code(self):
        self.assertEqual(normalize_two_factor_code(" 123-456 "), "123-456")
        for bad in ("123", "123456789012345678901234567890123", "12 34\n56", None, 123456):
            with self.subTest(bad=bad):
                with self.assertRaises(BrowserError) as ctx:
                    normalize_two_factor_code(bad)
                self.assertEqual(ctx.exception.code, "bad_code")
                if isinstance(bad, str) and len(bad.strip()) >= 4 and bad.strip() not in ("12 34\n56",):
                    self.assertNotIn(bad.strip(), ctx.exception.message)


class SidecarHVaultRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"JARVIS_VAULT_KEY": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_provider_key_goes_to_vault_and_status_never_shows_it(self):
        secret = "sk-sidecar-secret-123456"
        disp = Dispatcher(self.home)
        try:
            disp.dispatch("providers.add_key", {"provider_id": "openai", "key": secret, "label": "main"})
            self.assertNotIn(secret, (self.home / "providers.json").read_text(encoding="utf-8"))
            self.assertNotIn(secret, (self.home / "vault.json").read_text(encoding="utf-8"))
            self.assertNotIn(secret, json.dumps(disp.dispatch("providers.get", {})))
            status = disp.dispatch("vault.status", {})
            self.assertTrue(status["enabled"])
            self.assertEqual(status["entries"], 1)
            self.assertEqual(status["error"], "")
            cfg = json.loads((self.home / "providers.json").read_text(encoding="utf-8"))
            key_id = next(p for p in cfg["providers"] if p["id"] == "openai")["keys"][0]["id"]
            disp.dispatch("providers.remove_key", {"provider_id": "openai", "key_id": key_id})
            self.assertEqual(disp.dispatch("vault.status", {})["entries"], 0)
        finally:
            disp.shutdown({})

    def test_h5_switch_off_keeps_plaintext_and_on_moves_it(self):
        secret = "sk-toggle-secret-123456"
        disp = Dispatcher(self.home)
        try:
            disp.dispatch("features.set", {"feature_id": "H5", "enabled": False})
            disp.dispatch("providers.add_key", {"provider_id": "openai", "key": secret})
            self.assertIn(secret, (self.home / "providers.json").read_text(encoding="utf-8"))
            self.assertFalse((self.home / "vault.json").exists())
            disp.dispatch("features.set", {"feature_id": "H5", "enabled": True})
            self.assertNotIn(secret, (self.home / "providers.json").read_text(encoding="utf-8"))
            status = disp.dispatch("vault.status", {})
            self.assertTrue(status["enabled"])
            self.assertEqual(status["entries"], 1)
            disk = json.loads((self.home / "providers.json").read_text(encoding="utf-8"))
            openai = next(p for p in disk["providers"] if p["id"] == "openai")
            self.assertEqual(Vault(self.home).get(f"provider:openai:{openai['keys'][0]['id']}"), secret)
        finally:
            disp.shutdown({})

    def test_two_factor_route_needs_h5_and_rejects_a_bad_code_without_a_browser(self):
        disp = Dispatcher(self.home)
        try:
            with self.assertRaises(Exception) as bad:
                disp.dispatch("automation.two_factor", {"code": "12"})
            self.assertEqual(getattr(bad.exception, "code", ""), "bad_code")
            self.assertNotIn("12", getattr(bad.exception, "message", ""))
            disp.dispatch("features.set", {"feature_id": "H5", "enabled": False})
            with self.assertRaises(Exception) as off:
                disp.dispatch("automation.two_factor", {"code": "123456"})
            self.assertEqual(getattr(off.exception, "code", ""), "feature_disabled")
        finally:
            disp.shutdown({})


if __name__ == "__main__":
    unittest.main()
