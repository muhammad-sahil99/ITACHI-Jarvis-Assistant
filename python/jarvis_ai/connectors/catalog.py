"""Connector registry and the public connector list."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..automation.service import AutomationService
from .base import Connector, ConnectorError, ConnectorStatus
from .browser_sites import BROWSER_SITES, BrowserSiteConnector
from .http_api import LinearConnector, NotionConnector, SlackConnector, TelegramBotConnector, TrelloConnector
from .secrets import SecretStore
from .services import build_services
from .whatsapp import WhatsAppConnector

# Order is the order shown to the user. "build_level" is deliberately blunt:
# built = API logic exists and is tested against a fake service; it is not a
# claim of live-account testing. beta = UI automation, needs live testing.
# shell = browser page only. planned = not present.
CONNECTOR_ORDER = [
    "whatsapp", "telegram", "telegram_personal", "instagram",
    "slack", "notion", "linear", "trello",
    # G1: Google Workspace, Microsoft 365, Dropbox
    "gmail", "drive", "calendar", "gdocs", "gsheets", "outlook", "onedrive", "dropbox",
    # G2: chat and social
    "discord", "teams", "youtube", "facebook", "linkedin", "x",
    # G3: business services
    "shopify", "woocommerce", "stripe", "paypal", "quickbooks", "hubspot", "zoho", "salesforce", "asana", "jira", "github",
    # G4: official WhatsApp Business Cloud API (separate from personal WhatsApp)
    "whatsapp_business",
]

# Credential fields for the older API connectors; the G services carry their own list.
_LEGACY_CRED_FIELDS = {
    "slack": ("token",), "notion": ("token",), "linear": ("token",), "trello": ("key", "token"), "telegram": ("token",),
}


class ConnectorRegistry:
    def __init__(self, automation: AutomationService, voice: Any, home: Path | str, emit=None, transport=None, vault: Any = None,
                 use_vault: Any = None, features: Callable[[str], bool] | None = None):
        self.automation = automation
        self.voice = voice
        self.emit = emit or (lambda _n, _d: None)
        self.features = features or (lambda _fid: True)
        self.secrets = SecretStore(Path(home) / "connector-secrets.json", vault=vault, use_vault=use_vault)
        self.whatsapp = WhatsAppConnector(automation, voice, emit=self.emit, headless=False)
        self.api: dict[str, Connector] = {
            "slack": SlackConnector(transport),
            "notion": NotionConnector(transport),
            "linear": LinearConnector(transport),
            "trello": TrelloConnector(transport),
            "telegram": TelegramBotConnector(transport),
            **build_services(transport=transport, features=self.features),
        }
        self.browser: dict[str, Connector] = {
            cid: BrowserSiteConnector(automation, id=cid, name=name, url=url, capabilities=caps, missing=missing, emit=self.emit)
            for cid, name, url, caps, missing in BROWSER_SITES
        }
        self._all: dict[str, Connector] = {**self.api, **self.browser, "whatsapp": self.whatsapp}
        self._restore_api_sessions()

    def _restore_api_sessions(self) -> None:
        """Reconnect API connectors from the user's protected local store, once each."""
        for cid, conn in self.api.items():
            creds = self.secrets.get(cid)
            if not creds:
                continue
            try:
                conn.connect(creds)
            except ConnectorError as exc:
                if exc.code == "feature_disabled":
                    continue  # keep the saved credential; the connector stays disconnected while its switch is off
                with conn._lock:
                    conn._state = "needs_auth" if exc.code in ("auth", "needs_auth") else "error"
                    conn._detail = exc.message
                    conn._requires_user = True
                    conn._last_error = exc.message

    def get(self, connector_id: str) -> Connector:
        conn = self._all.get(connector_id)
        if conn is None:
            raise ConnectorError("unknown_connector", f"Unknown connector: {connector_id}")
        return conn

    def list(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cid in CONNECTOR_ORDER:
            conn = self._all.get(cid)
            if conn is None:
                out.append(ConnectorStatus(id=cid, name=cid.title(), build_level="planned", detail="Planned.").dict())
            else:
                out.append(conn.status().dict())
        return out

    def status(self, connector_id: str) -> dict[str, Any]:
        return self.get(connector_id).status().dict()

    def connect(self, connector_id: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        conn = self.get(connector_id)
        status = conn.connect(args)
        if connector_id in self.api and status.state == "ready":
            cred_fields = getattr(conn, "cred_fields", None) or _LEGACY_CRED_FIELDS.get(connector_id, ())
            creds = {k: str(args.get(k) or "").strip() for k in cred_fields if str(args.get(k) or "").strip()}
            if creds:
                self.secrets.set(connector_id, creds)
        return status.dict()

    def disconnect(self, connector_id: str) -> dict[str, Any]:
        conn = self.get(connector_id)
        status = conn.disconnect()
        if connector_id in self.api:
            self.secrets.delete(connector_id)
        return status.dict()

    def observe(self, connector_id: str) -> dict[str, Any]:
        return self.get(connector_id).observe()

    def actions(self) -> dict[str, list[str]]:
        """Real connector.<id>.<action> names for the agent tool catalogue."""
        return {cid: list(getattr(conn, "actions", []) or []) for cid, conn in self._all.items()}

    def act(self, connector_id: str, action: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.get(connector_id).act(action, args or {})

    def verify(self, connector_id: str, action: str, args: dict[str, Any] | None, evidence: dict[str, Any] | None) -> dict[str, Any]:
        result = self.get(connector_id).verify(action, args or {}, evidence or {})
        unverifiable = bool(result.get("unverifiable"))
        verified = bool(result.get("verified")) and not unverifiable
        # H1 three-state result: verified, failed or unknown (no independent read-back).
        state = "unknown" if unverifiable else ("verified" if verified else "failed")
        return {"verified": verified, "state": state, "detail": result.get("detail", ""), "raw": result}

    def recover(self, connector_id: str) -> dict[str, Any]:
        conn = self.get(connector_id)
        if isinstance(conn, WhatsAppConnector):
            return conn.recover()
        return conn.observe()

    def pause(self, connector_id: str) -> dict[str, Any]:
        return self.get(connector_id).pause().dict()

    def resume(self, connector_id: str) -> dict[str, Any]:
        return self.get(connector_id).resume().dict()

    def take_over(self, connector_id: str) -> dict[str, Any]:
        return self.get(connector_id).take_over().dict()

    def hand_back(self, connector_id: str) -> dict[str, Any]:
        return self.get(connector_id).hand_back().dict()

    def close(self) -> None:
        try:
            self.automation.close()
        except Exception:
            pass
