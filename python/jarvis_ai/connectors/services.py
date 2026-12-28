"""G1-G4: API connectors for Google, Microsoft, chat/social, business services and WhatsApp Cloud API.

Every action calls the service's documented REST endpoint with the user's own
token (no shared keys, no scraping). Send and write actions are verified by
reading the object back from the service. Where a service gives no read-back
(WhatsApp Cloud API messages), the result is marked unverifiable instead of
being reported as verified. Fake HTTP tests cover the logic; live accounts were
not tested here.
"""
from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..providers import HttpTransport, HttpResponse, RawBody
from .base import ConnectorError, ConnectorStatus
from .http_api import ApiConnector

_URL_TOKEN = re.compile(r"\{(\w+)(?:\|(path|raw))?\}")
MAX_UPLOAD_BYTES = 20_000_000


def q(value: Any, *, kind: str | None = None) -> str:
    text = "" if value is None else str(value)
    return urllib.parse.quote(text, safe="/" if kind == "path" else "")


def fill(template: str, values: dict[str, Any], *, encode: bool = True) -> str:
    """Put values into a URL template. encode=False is for base URLs (a full https:// address must stay as typed)."""

    def sub(match: "re.Match[str]") -> str:
        name, kind = match.group(1), match.group(2)
        value = values.get(name)
        if value is None or str(value) == "":
            raise ConnectorError("bad_request", f"Missing value: {name}")
        if kind == "raw" or not encode:
            return str(value)
        return q(value, kind=kind)

    return _URL_TOKEN.sub(sub, template)


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _b64url_decode(text: str) -> bytes:
    raw = str(text or "")
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


@dataclass
class Action:
    method: str
    url: str
    needs: tuple[str, ...] = ()
    query: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    body: Callable[[dict[str, Any]], Any] | None = None
    pick: Callable[[Any], dict[str, Any]] | None = None
    from_response: Callable[[HttpResponse], dict[str, Any]] | None = None


@dataclass
class OAuthClient:
    url: str
    form_type: str = "application/x-www-form-urlencoded"
    form: Callable[[dict[str, Any]], bytes] | None = None


@dataclass
class ServiceSpec:
    id: str
    name: str
    feature: str
    creds: tuple[str, ...]
    base: str
    identity: Action | None = None
    account: Callable[[dict[str, Any]], str] | None = None
    actions: dict[str, Action] = field(default_factory=dict)
    verifies: dict[str, Callable[[Any, dict[str, Any], dict[str, Any]], dict[str, Any]]] = field(default_factory=dict)
    custom: dict[str, Callable[[Any, dict[str, Any]], dict[str, Any]]] = field(default_factory=dict)
    verify_custom: dict[str, Callable[[Any, dict[str, Any], dict[str, Any]], dict[str, Any]]] = field(default_factory=dict)
    unverifiable: dict[str, str] = field(default_factory=dict)
    headers: Callable[[dict[str, Any]], dict[str, str]] | None = None
    optional: tuple[str, ...] = ()
    defaults: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    auth_help: str = ""
    transport: str = "api"
    oauth: OAuthClient | None = None


def _readback(url: str, check: Callable[[Any, dict[str, Any], dict[str, Any]], bool], *, method: str = "GET",
              query: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
              detail_ok: str = "Read-back matched what was sent.", detail_no: str = "Read-back did not match what was sent."):
    """Verify a write action by reading the object back from the service."""

    def _verify(conn: "RestConnector", args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
        conn._feature_on()
        merged = {k: v for k, v in evidence.items() if isinstance(v, (str, int, float)) and k not in args}
        values = {**args, **merged}
        try:
            payload = conn.fetch(method, conn.render(url, values), query=query(args) if query else None).payload
        except ConnectorError as exc:
            return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
        ok = bool(check(payload, args, evidence))
        return {"verified": ok, "detail": detail_ok if ok else detail_no}

    return _verify


class RestConnector(ApiConnector):
    """Generic API connector driven by a ServiceSpec. One real HTTP client for all services."""

    def __init__(self, spec: ServiceSpec, transport: HttpTransport | None = None, features: Callable[[str], bool] | None = None):
        super().__init__(transport)
        self.spec = spec
        self.id = spec.id
        self.name = spec.name
        self.feature = spec.feature
        self._features = features or (lambda _fid: True)
        self.build_level = "built"
        self.transport = spec.transport
        self.cred_fields = tuple(spec.creds) + tuple(spec.optional)
        self.capabilities = list(spec.actions) + [a for a in spec.custom if a not in spec.actions]
        self.actions = list(self.capabilities)
        self.missing = list(spec.missing)
        self._token_expires = 0.0

    # ---------- helpers ----------
    def _feature_on(self) -> None:
        try:
            on = bool(self._features(self.feature))
        except Exception:
            on = True
        if not on:
            raise ConnectorError("feature_disabled", f"The {self.feature} feature switch is off ({self.name}).")

    def _scrub(self, text: str) -> str:
        out = str(text or "")
        for value in self._creds.values():
            if isinstance(value, str) and len(value) >= 4 and value in out:
                out = out.replace(value, "***")
        return out

    def _headers(self) -> dict[str, str]:
        hdrs = {"Accept": "application/json", "User-Agent": "Jarvis-Desktop/0.1"}
        if self.spec.oauth:
            hdrs["Authorization"] = f"Bearer {self._creds.get('access_token', '')}"
        elif self.spec.headers:
            hdrs.update(self.spec.headers(self._creds) or {})
        return hdrs

    def render(self, url: str, values: dict[str, Any]) -> str:
        merged = {**values, **self._creds}
        if "://" in url:
            return fill(url, merged)
        base = self.spec.base(merged) if callable(self.spec.base) else fill(self.spec.base, merged, encode=False)
        suffix = fill(url, merged).lstrip("/") if url else ""
        return base.rstrip("/") + ("/" + suffix if suffix else "")

    def fetch(self, method: str, url: str, *, query: dict[str, Any] | None = None, body: Any = None,
              headers: dict[str, str] | None = None, timeout: float = 60.0) -> HttpResponse:
        full = url
        if query:
            clean = {k: v for k, v in query.items() if v is not None and v != ""}
            if clean:
                full += ("&" if "?" in full else "?") + urllib.parse.urlencode(clean, doseq=True)
        hdrs = {**self._headers(), **(headers or {})}
        if isinstance(body, RawBody):
            hdrs.setdefault("Content-Type", body.content_type)
        try:
            return self._request(method, full, headers=hdrs, body=body, timeout=timeout)
        except ConnectorError as exc:
            raise ConnectorError(exc.code, self._scrub(exc.message), state=exc.state, requires_user=exc.requires_user) from exc

    def _obtain_token(self) -> None:
        oauth = self.spec.oauth
        client_id = str(self._creds.get("client_id") or "")
        client_secret = str(self._creds.get("client_secret") or "")
        if not client_id or not client_secret:
            raise ConnectorError("needs_auth", f"Connect {self.name} first. {self.spec.auth_help}", state="needs_auth", requires_user=True)
        base = self.spec.base(self._creds) if callable(self.spec.base) else fill(self.spec.base, self._creds, encode=False)
        url = fill(oauth.url, {"base": base.rstrip("/")}, encode=False)
        body = oauth.form(self._creds) if oauth.form else b"grant_type=client_credentials"
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
        try:
            resp = self._request("POST", url, headers={"Authorization": f"Basic {basic}", "Content-Type": oauth.form_type, "Accept": "application/json"},
                                 body=RawBody(body, oauth.form_type))
        except ConnectorError as exc:
            raise ConnectorError("needs_auth" if exc.code == "needs_auth" else exc.code, self._scrub(exc.message), state=exc.state, requires_user=exc.requires_user) from exc
        data = resp.payload if isinstance(resp.payload, dict) else {}
        token = data.get("access_token")
        if not token:
            raise ConnectorError("needs_auth", f"{self.name} did not return an access token.", state="needs_auth", requires_user=True)
        self._creds["access_token"] = str(token)
        try:
            expires = int(data.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires = 3600
        self._token_expires = time.time() + expires - 60

    def _normalize_creds(self, creds: dict[str, str]) -> dict[str, str]:
        """Clean addresses the user typed: strip spaces, trailing slashes and common URL noise."""
        out = dict(creds)
        for key in ("store_url", "base_url", "instance_url", "api_domain"):
            value = str(out.get(key) or "").strip().rstrip("/")
            if value:
                if "://" not in value:
                    value = "https://" + value
                if not value.lower().startswith(("https://", "http://localhost")):
                    raise ConnectorError("bad_request", f"{key} must be an https:// address.", state="needs_auth", requires_user=True)
                out[key] = value
        shop = str(out.get("shop") or "").strip().lower()
        if shop:
            shop = re.sub(r"^https?://", "", shop).strip("/").split("/")[0]
            shop = re.sub(r"\.myshopify\.com$", "", shop)
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", shop):
                raise ConnectorError("bad_request", "shop must be the store handle, e.g. my-store.", state="needs_auth", requires_user=True)
            out["shop"] = shop
        for key, value in self.spec.defaults.items():
            if not out.get(key):
                out[key] = value
        return out

    # ---------- connector contract ----------
    def connect(self, args: dict[str, Any]) -> ConnectorStatus:
        self._feature_on()
        args = args or {}
        creds = {name: str(args.get(name) or "").strip() for name in self.cred_fields}
        missing = [n for n in self.spec.creds if not creds.get(n)]
        if missing:
            raise ConnectorError("needs_auth", f"Connect {self.name} first. Needs: {', '.join(self.spec.creds)}. {self.spec.auth_help}".strip(), state="needs_auth", requires_user=True)
        creds = self._normalize_creds(creds)
        self._creds = creds
        self._token_expires = 0.0
        try:
            if self.spec.oauth:
                self._obtain_token()
            result = self._run_identity()
        except ConnectorError as exc:
            self._creds = {}
            self._token_expires = 0.0
            code = "needs_auth" if exc.code in ("needs_auth", "auth") else exc.code
            raise ConnectorError(code, self._scrub(exc.message), state=exc.state or ("needs_auth" if code == "needs_auth" else self._state), requires_user=code == "needs_auth") from exc
        self._account = ""
        if self.spec.account and self.spec.identity is not None:
            try:
                self._account = str(self.spec.account(result) or "")[:120]
            except Exception:
                self._account = ""
        if self.spec.identity is None:
            detail = "Token saved. This service has no identity endpoint; the token is checked on the first action."
        else:
            detail = f"Connected as {self._account}." if self._account else "Token accepted by the service."
        return self._set("ready", detail, requires_user=False)

    def _run_identity(self) -> dict[str, Any]:
        act = self.spec.identity
        if act is None:
            return {}
        return self._run(act, {})

    def observe(self) -> dict[str, Any]:
        self._feature_on()
        if self.spec.identity is None:
            return {"ok": True, "detail": "Saved token. Checked on the first action."}
        try:
            self._run_identity()
            self._set("ready", "Connected.")
            return {"ok": True, "detail": "ready"}
        except ConnectorError as exc:
            needs = exc.code in ("needs_auth", "auth")
            self._set("needs_auth" if needs else "error", exc.message, requires_user=needs)
            return {"ok": False, "detail": exc.message}

    def _run(self, act: Action, args: dict[str, Any]) -> dict[str, Any]:
        for name in act.needs:
            if str(args.get(name) or "").strip() == "":
                raise ConnectorError("bad_request", f"{name} is required for this {self.name} action.")
        if self.spec.oauth and time.time() >= self._token_expires:
            self._obtain_token()
        values = {**self._creds, **args}
        url = self.render(act.url, values)
        query = act.query(args) if act.query else None
        body = act.body(args) if act.body else None
        resp = self.fetch(act.method, url, query=query, body=body)
        if act.from_response:
            out = act.from_response(resp)
        else:
            payload = resp.payload
            out = act.pick(payload) if act.pick else (dict(payload) if isinstance(payload, dict) else {"result": payload})
        if not isinstance(out, dict):
            out = {"result": out}
        return out

    def act(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        self._require_ai()
        self._feature_on()
        args = args or {}
        if action in self.spec.custom:
            return {"ok": True, **self.spec.custom[action](self, args)}
        act = self.spec.actions.get(action)
        if act is None:
            raise ConnectorError("unsupported", f"{self.name} action '{action}' is not built. Missing: {', '.join(self.spec.missing)}.")
        return {"ok": True, **self._run(act, args)}

    def verify(self, action: str, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
        self._feature_on()
        args = args or {}
        evidence = evidence or {}
        if action in self.spec.unverifiable:
            return {"verified": False, "detail": self.spec.unverifiable[action], "unverifiable": True}
        if action in self.spec.verify_custom:
            return self.spec.verify_custom[action](self, args, evidence)
        verifier = self.spec.verifies.get(action)
        if verifier is not None:
            return verifier(self, args, evidence)
        obs = self.observe() if not evidence else {"ok": True, "detail": ""}
        if not obs.get("ok"):
            return {"verified": False, "detail": obs.get("detail", "")}
        return {"verified": False, "detail": f"{self.name} has no independent read-back for '{action}'. Check the returned data yourself.", "unverifiable": True}

    def status(self) -> ConnectorStatus:
        st = super().status()
        st.extra.update({"cred_fields": list(self.cred_fields), "auth_help": self.spec.auth_help, "feature": self.feature})
        return st


# =====================================================================
# Shared request helpers for specs and custom actions
# =====================================================================

def _local_file(path: str) -> tuple[bytes, str]:
    if not str(path or "").strip():
        raise ConnectorError("bad_request", "local_path is required: the full path of the local file.")
    target = Path(str(path)).expanduser()
    if not target.is_file():
        raise ConnectorError("not_found", f"File not found: {target.name}")
    if target.stat().st_size > MAX_UPLOAD_BYTES:
        raise ConnectorError("too_large", "The file is larger than the 20 MB upload limit.")
    return target.read_bytes(), target.name


def _save_bytes(args: dict[str, Any], data: bytes, default_name: str) -> dict[str, Any]:
    local = str(args.get("local_path") or "").strip()
    if not local:
        raise ConnectorError("bad_request", "local_path is required to save the download.")
    target = Path(local).expanduser()
    if not data:
        raise ConnectorError("download_failed", "The service returned no file content.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"saved_to": str(target), "bytes": len(data), "name": default_name}


def _verify_saved(conn: "RestConnector", args: dict[str, Any], evidence: dict[str, Any], metadata_url: str,
                  size_of: Callable[[Any], int | None], *, query: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> dict[str, Any]:
    target = Path(str(args.get("local_path") or "").strip()).expanduser()
    if not str(args.get("local_path") or "").strip() or not target.is_file():
        return {"verified": False, "detail": "The saved file was not found on disk."}
    local_size = target.stat().st_size
    try:
        payload = conn.fetch("GET", conn.render(metadata_url, {**args, **evidence}), query=query(args) if query else None).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    remote = size_of(payload)
    ok = remote is not None and int(remote) == int(local_size) and local_size > 0
    return {"verified": ok, "detail": "Saved file size matches the service metadata." if ok else "Saved file size does not match the service metadata."}


def _bytes_response(resp: HttpResponse) -> bytes:
    return resp.raw or (resp.text or "").encode("utf-8")


def _header(resp: HttpResponse, name: str) -> str:
    low = name.lower()
    for key, value in (resp.headers or {}).items():
        if str(key).lower() == low:
            return str(value)
    return ""


# =====================================================================
# G1: Google Workspace, Microsoft 365, Dropbox
# =====================================================================

# ---------- Gmail ----------
def _gmail_headers(payload: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for header in ((payload if isinstance(payload, dict) else {}).get("payload") or {}).get("headers") or []:
        name = str(header.get("name") or "").lower()
        if name in ("subject", "from", "to", "cc", "date") and name not in out:
            out[name] = str(header.get("value") or "")
    return out


def _gmail_text(part: Any) -> str:
    if not isinstance(part, dict):
        return ""
    mime = str(part.get("mimeType") or "")
    data = (part.get("body") or {}).get("data")
    if mime == "text/plain" and data:
        return _b64url_decode(str(data)).decode("utf-8", errors="replace")
    if mime.startswith("multipart/"):
        for child in part.get("parts") or []:
            text = _gmail_text(child)
            if text:
                return text
    return ""


def _gmail_raw(args: dict[str, Any]) -> str:
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["To"] = str(args.get("to") or "")
    msg["From"] = "me"
    if args.get("cc"):
        msg["Cc"] = str(args["cc"])
    if args.get("bcc"):
        msg["Bcc"] = str(args["bcc"])
    msg["Subject"] = str(args.get("subject") or "")
    msg.set_content(str(args.get("body") or ""))
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


GMAIL = ServiceSpec(
    id="gmail", name="Gmail", feature="G1", creds=("token",), base="https://gmail.googleapis.com/gmail/v1/users/me",
    identity=Action("GET", "/profile", pick=lambda p: {"email": (p or {}).get("emailAddress", ""), "messages": (p or {}).get("messagesTotal")}),
    account=lambda r: str(r.get("email") or ""),
    auth_help="Paste a Google OAuth access token with gmail.readonly and gmail.send scope.",
    missing=["OAuth sign-in window", "labels", "attachments", "drafts"],
    actions={
        "list_messages": Action("GET", "/messages", query=lambda a: {"q": a.get("query"), "maxResults": _int(a.get("max_results"), 20, 1, 100)},
                                pick=lambda p: {"messages": [{"id": m.get("id"), "thread_id": m.get("threadId")} for m in ((p or {}).get("messages") or [])], "total": (p or {}).get("resultSizeEstimate")}),
        "read_message": Action("GET", "/messages/{id}", needs=("id",), query=lambda a: {"format": "full"},
                               pick=lambda p: {"id": (p or {}).get("id"), "thread_id": (p or {}).get("threadId"), "snippet": (p or {}).get("snippet", ""),
                                               "body": _gmail_text((p or {}).get("payload") or {})[:20000], **_gmail_headers(p)}),
        "send_message": Action("POST", "/messages/send", needs=("to", "subject", "body"), body=lambda a: {"raw": _gmail_raw(a)},
                               pick=lambda p: {"id": (p or {}).get("id"), "thread_id": (p or {}).get("threadId"), "accepted": True}),
    },
)


def _verify_gmail_send(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    mid = str(evidence.get("id") or "")
    if not mid:
        return {"verified": False, "detail": "No message id to read back."}
    try:
        payload = conn.fetch("GET", conn.render("/messages/{id}", {"id": mid}), query={"format": "metadata", "metadataHeaders": ["Subject", "To"]}).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    headers = _gmail_headers(payload)
    ok = str((payload or {}).get("id")) == mid and headers.get("subject", "") == str(args.get("subject") or "") and str(args.get("to") or "").split(",")[0].strip().lower() in headers.get("to", "").lower()
    return {"verified": ok, "detail": "Sent message read back from Gmail." if ok else "The read-back message does not match what was sent."}


GMAIL.verifies["send_message"] = _verify_gmail_send


# ---------- Google Drive ----------
DRIVE_JSON = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"
DRIVE_FILE_FIELDS = "id,name,mimeType,size,webViewLink,modifiedTime"


def _mime_for(name: str) -> str:
    ext = Path(name).suffix.lower()
    return {
        ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".json": "application/json", ".pdf": "application/pdf",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".zip": "application/zip",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }.get(ext, "application/octet-stream")


def _multipart(metadata: dict[str, Any], data: bytes, mime: str) -> RawBody:
    boundary = "jarvis" + uuid.uuid4().hex
    head = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" + json.dumps(metadata) + "\r\n"
            f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return RawBody(head + data + tail, f"multipart/related; boundary={boundary}")


def _drive_upload(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    data, local_name = _local_file(str(args.get("local_path") or ""))
    name = str(args.get("name") or local_name).strip() or local_name
    metadata: dict[str, Any] = {"name": name}
    if args.get("folder_id"):
        metadata["parents"] = [str(args["folder_id"])]
    body = _multipart(metadata, data, str(args.get("mime_type") or _mime_for(name)))
    resp = conn.fetch("POST", DRIVE_UPLOAD, body=body)
    payload = resp.payload if isinstance(resp.payload, dict) else {}
    return {"id": payload.get("id"), "name": payload.get("name", name), "size": payload.get("size", len(data))}


def _drive_download(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    file_id = str(args.get("id") or "").strip()
    if not file_id:
        raise ConnectorError("bad_request", "id is required: the Drive file id.")
    meta = conn.fetch("GET", conn.render("/files/{id}", {"id": file_id}), query={"fields": "id,name,size"}).payload or {}
    resp = conn.fetch("GET", conn.render("/files/{id}", {"id": file_id}), query={"alt": "media"})
    saved = _save_bytes(args, _bytes_response(resp), str(meta.get("name") or file_id))
    return {"id": file_id, **saved}


def _drive_size(payload: Any) -> int | None:
    try:
        return int((payload or {}).get("size"))
    except (TypeError, ValueError):
        return None


DRIVE = ServiceSpec(
    id="drive", name="Google Drive", feature="G1", creds=("token",), base=DRIVE_JSON,
    identity=Action("GET", "/about", query=lambda a: {"fields": "user(displayName,emailAddress)"}, pick=lambda p: {"email": (((p or {}).get("user") or {}).get("emailAddress") or ""), "name": (((p or {}).get("user") or {}).get("displayName") or "")}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Paste a Google OAuth access token with drive.file (or drive.readonly) scope.",
    missing=["OAuth sign-in window", "share / permissions", "move and rename", "docs/sheets native export"],
    actions={
        "list_files": Action("GET", "/files", query=lambda a: {"q": a.get("query"), "pageSize": _int(a.get("max_results"), 20, 1, 100), "fields": "files(" + DRIVE_FILE_FIELDS + ")"},
                             pick=lambda p: {"files": (p or {}).get("files") or []}),
        "create_folder": Action("POST", "/files", needs=("name",), body=lambda a: {"name": str(a.get("name")), "mimeType": "application/vnd.google-apps.folder", **({"parents": [str(a["parent_id"])]} if a.get("parent_id") else {})},
                                pick=lambda p: {"id": (p or {}).get("id"), "name": (p or {}).get("name")}),
    },
    verifies={
        "create_folder": _readback("/files/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and (p or {}).get("name") == a.get("name"), query=lambda a: {"fields": "id,name"}),
        "upload_file": _readback("/files/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and int((p or {}).get("size") or -1) == int(e.get("size") or 0), query=lambda a: {"fields": "id,name,size"}),
    },
    custom={"upload_file": _drive_upload, "download_file": _drive_download},
    verify_custom={"download_file": lambda conn, a, e: _verify_saved(conn, a, e, "/files/{id}", _drive_size, query=lambda args: {"fields": "id,size"})},
)


# ---------- Google Calendar ----------
def _calendar_event_pick(p: Any) -> dict[str, Any]:
    return {
        "id": (p or {}).get("id"), "summary": (p or {}).get("summary", ""),
        "start": ((p or {}).get("start") or {}).get("dateTime") or ((p or {}).get("start") or {}).get("date"),
        "end": ((p or {}).get("end") or {}).get("dateTime") or ((p or {}).get("end") or {}).get("date"),
        "location": (p or {}).get("location", ""), "link": (p or {}).get("htmlLink", ""),
        "attendees": [str(x.get("email") or "") for x in ((p or {}).get("attendees") or []) if isinstance(x, dict)],
    }


def _calendar_body(args: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {"summary": str(args.get("summary") or ""), "start": {"dateTime": str(args.get("start") or "")}, "end": {"dateTime": str(args.get("end") or "")}}
    timezone = str(args.get("time_zone") or "")
    if timezone:
        body["start"]["timeZone"] = timezone
        body["end"]["timeZone"] = timezone
    if args.get("description"):
        body["description"] = str(args["description"])
    if args.get("location"):
        body["location"] = str(args["location"])
    attendees = args.get("attendees")
    if isinstance(attendees, str):
        attendees = [x.strip() for x in attendees.split(",") if x.strip()]
    if isinstance(attendees, list) and attendees:
        body["attendees"] = [{"email": str(x)} for x in attendees][:50]
    return body


CALENDAR = ServiceSpec(
    id="calendar", name="Google Calendar", feature="G1", creds=("token",), base="https://www.googleapis.com/calendar/v3",
    identity=Action("GET", "/calendars/primary", pick=lambda p: {"id": (p or {}).get("id", ""), "summary": (p or {}).get("summary", "")}),
    account=lambda r: str(r.get("summary") or r.get("id") or ""),
    auth_help="Paste a Google OAuth access token with calendar.events scope.",
    missing=["OAuth sign-in window", "update / delete events", "recurring rules", "reminders"],
    actions={
        "list_events": Action("GET", "/calendars/primary/events",
                              query=lambda a: {"timeMin": a.get("time_min"), "timeMax": a.get("time_max"), "maxResults": _int(a.get("max_results"), 20, 1, 100), "singleEvents": "true", "orderBy": "startTime"},
                              pick=lambda p: {"events": [_calendar_event_pick(e) for e in ((p or {}).get("items") or [])]}),
        "create_event": Action("POST", "/calendars/primary/events", needs=("summary", "start", "end"), body=_calendar_body, pick=_calendar_event_pick),
        "get_event": Action("GET", "/calendars/primary/events/{id}", needs=("id",), pick=_calendar_event_pick),
    },
    verifies={
        "create_event": _readback("/calendars/primary/events/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and (p or {}).get("summary") == a.get("summary")),
    },
)


# ---------- Google Docs ----------
def _docs_text(payload: Any) -> str:
    out: list[str] = []
    for item in (((payload or {}).get("body") or {}).get("content") or []):
        for el in (item.get("paragraph") or {}).get("elements") or []:
            text = (el.get("textRun") or {}).get("content")
            if text:
                out.append(str(text))
    return "".join(out)


GDOCS = ServiceSpec(
    id="gdocs", name="Google Docs", feature="G1", creds=("token",), base="https://docs.googleapis.com/v1",
    identity=None, account=None,
    auth_help="Paste a Google OAuth access token with documents scope. The first document read or created sets the account name.",
    missing=["OAuth sign-in window", "formatting changes", "tables and images", "comments"],
    actions={
        "create_document": Action("POST", "/documents", needs=("title",), body=lambda a: {"title": str(a.get("title"))}, pick=lambda p: {"document_id": (p or {}).get("documentId"), "title": (p or {}).get("title")}),
        "read_document": Action("GET", "/documents/{document_id}", needs=("document_id",), pick=lambda p: {"document_id": (p or {}).get("documentId"), "title": (p or {}).get("title", ""), "text": _docs_text(p)[:20000]}),
        "append_text": Action("POST", "/documents/{document_id}:batchUpdate", needs=("document_id", "text"),
                              body=lambda a: {"requests": [{"insertText": {"endOfSegmentLocation": {}, "text": str(a.get("text")) + "\n"}}]},
                              pick=lambda p: {"document_id": (p or {}).get("documentId"), "replies": len((p or {}).get("replies") or [])}),
    },
)


def _verify_docs_append(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = conn.fetch("GET", conn.render("/documents/{document_id}", args)).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    ok = str(args.get("text") or "") in _docs_text(payload)
    return {"verified": ok, "detail": "The document read-back contains the saved text." if ok else "The document read-back does not contain the saved text."}


def _verify_docs_create(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = conn.fetch("GET", conn.render("/documents/{document_id}", {"document_id": evidence.get("document_id") or ""})).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    ok = str((payload or {}).get("documentId") or "") == str(evidence.get("document_id") or "") and (payload or {}).get("title") == args.get("title")
    return {"verified": ok, "detail": "Document read back from Google Docs." if ok else "The document read-back does not match."}


GDOCS.verifies.update({"create_document": _verify_docs_create, "append_text": _verify_docs_append})


# ---------- Google Sheets ----------
GSHEETS = ServiceSpec(
    id="gsheets", name="Google Sheets", feature="G1", creds=("token",), base="https://sheets.googleapis.com/v4",
    identity=None, account=None,
    auth_help="Paste a Google OAuth access token with spreadsheets scope.",
    missing=["OAuth sign-in window", "formatting and formulas beyond USER_ENTERED", "new sheets inside a file", "charts"],
    actions={
        "read_range": Action("GET", "/spreadsheets/{spreadsheet_id}/values/{range}", needs=("spreadsheet_id", "range"), pick=lambda p: {"range": (p or {}).get("range"), "values": (p or {}).get("values") or []}),
        "write_range": Action("PUT", "/spreadsheets/{spreadsheet_id}/values/{range}", needs=("spreadsheet_id", "range", "values"),
                              query=lambda a: {"valueInputOption": "USER_ENTERED"},
                              body=lambda a: {"values": _rows(a.get("values"))},
                              pick=lambda p: {"updated_range": (p or {}).get("updatedRange"), "updated_cells": (p or {}).get("updatedCells")}),
        "append_row": Action("POST", "/spreadsheets/{spreadsheet_id}/values/{range}:append", needs=("spreadsheet_id", "range", "values"),
                             query=lambda a: {"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
                             body=lambda a: {"values": _rows(a.get("values"))[:1]},
                             pick=lambda p: {"updated_range": ((p or {}).get("updates") or {}).get("updatedRange"), "updated_rows": ((p or {}).get("updates") or {}).get("updatedRows")}),
        "create_spreadsheet": Action("POST", "/spreadsheets", needs=("title",), body=lambda a: {"properties": {"title": str(a.get("title"))}},
                                     pick=lambda p: {"spreadsheet_id": (p or {}).get("spreadsheetId"), "title": ((p or {}).get("properties") or {}).get("title", ""), "url": (p or {}).get("spreadsheetUrl")}),
    },
)


def _rows(values: Any) -> list[list[str]]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return [[str(values)]]
    if not values:
        return []
    if all(not isinstance(v, (list, tuple)) for v in values):
        return [[str(v) for v in values]]
    return [[str(c) for c in row] if isinstance(row, (list, tuple)) else [str(row)] for row in values]


def _sheets_values(payload: Any) -> list[list[str]]:
    return [[str(c) for c in row] for row in ((payload or {}).get("values") or []) if isinstance(row, list)]


def _verify_sheets_write(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = conn.fetch("GET", conn.render("/spreadsheets/{spreadsheet_id}/values/{range}", args)).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    got = _sheets_values(payload)
    wanted = [row for row in _rows(args.get("values")) if any(cell != "" for cell in row)]
    ok = bool(wanted) and all(row in got for row in wanted)
    return {"verified": ok, "detail": "Range read-back contains the written rows." if ok else "Range read-back does not contain the written rows."}


def _verify_sheets_create(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = conn.fetch("GET", conn.render("/spreadsheets/{spreadsheet_id}", {"spreadsheet_id": evidence.get("spreadsheet_id") or ""}), query={"fields": "spreadsheetId,properties.title"}).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    ok = (payload or {}).get("spreadsheetId") == evidence.get("spreadsheet_id") and ((payload or {}).get("properties") or {}).get("title") == args.get("title")
    return {"verified": ok, "detail": "Spreadsheet read back from Google Sheets." if ok else "The spreadsheet read-back does not match."}


GSHEETS.verifies.update({"write_range": _verify_sheets_write, "append_row": _verify_sheets_write, "create_spreadsheet": _verify_sheets_create})


# ---------- Outlook (Microsoft Graph mail + calendar) ----------
GRAPH = "https://graph.microsoft.com/v1.0"


def _graph_recipients(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        value = [x.strip() for x in value.split(",") if x.strip()]
    if not isinstance(value, list):
        return []
    return [{"emailAddress": {"address": str(x)}} for x in value if str(x).strip()][:50]


def _strip_html(text: str) -> str:
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", str(text or ""), flags=re.I | re.S)
    cleaned = re.sub(r"<br\s*/?>|</p>|</div>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    import html as _html

    return re.sub(r"[ \t]+", " ", _html.unescape(cleaned)).strip()


def _graph_msg_pick(p: Any) -> dict[str, Any]:
    p = p if isinstance(p, dict) else {}
    sender = ((p.get("from") or {}).get("emailAddress") or {}).get("address", "")
    return {"id": p.get("id"), "subject": p.get("subject", ""), "from": sender, "received": p.get("receivedDateTime", ""), "preview": p.get("bodyPreview", ""),
            "body": _strip_html((p.get("body") or {}).get("content", ""))[:20000]}


def _graph_mail_body(args: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"subject": str(args.get("subject") or ""), "body": {"contentType": "Text", "content": str(args.get("body") or "")}, "toRecipients": _graph_recipients(args.get("to"))}
    if args.get("cc"):
        message["ccRecipients"] = _graph_recipients(args.get("cc"))
    if args.get("bcc"):
        message["bccRecipients"] = _graph_recipients(args.get("bcc"))
    return {"message": message, "saveToSentItems": True}


def _verify_outlook_send(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = conn.fetch("GET", conn.render("/me/mailFolders/sentitems/messages", {}),
                             query={"$top": 15, "$select": "id,subject,toRecipients,sentDateTime", "$orderby": "sentDateTime desc"}).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    wanted = str(args.get("subject") or "").strip()
    first_to = str(args.get("to") or "").split(",")[0].strip().lower()
    for item in (payload or {}).get("value") or []:
        if str(item.get("subject") or "").strip() != wanted:
            continue
        tos = [str(((r.get("emailAddress") or {}).get("address") or "")).lower() for r in (item.get("toRecipients") or []) if isinstance(r, dict)]
        if not first_to or first_to in tos:
            return {"verified": True, "detail": "Sent message found in Sent Items."}
    return {"verified": False, "detail": "The message was accepted, but it was not found in Sent Items."}


def _outlook_event_pick(p: Any) -> dict[str, Any]:
    p = p if isinstance(p, dict) else {}
    return {"id": p.get("id"), "subject": p.get("subject", ""), "start": (p.get("start") or {}).get("dateTime"), "end": (p.get("end") or {}).get("dateTime"),
            "location": ((p.get("location") or {}).get("displayName") or ""), "link": p.get("webLink", "")}


def _outlook_event_body(args: dict[str, Any]) -> dict[str, Any]:
    tz = str(args.get("time_zone") or "UTC")
    return {"subject": str(args.get("subject") or ""), "start": {"dateTime": str(args.get("start") or ""), "timeZone": tz}, "end": {"dateTime": str(args.get("end") or ""), "timeZone": tz},
            **({"body": {"contentType": "Text", "content": str(args["body"])}} if args.get("body") else {}),
            **({"location": {"displayName": str(args["location"])}} if args.get("location") else {})}


OUTLOOK = ServiceSpec(
    id="outlook", name="Outlook (Microsoft Graph)", feature="G1", creds=("token",), base=GRAPH,
    identity=Action("GET", "/me", query=lambda a: {"$select": "displayName,userPrincipalName,mail"}, pick=lambda p: {"name": (p or {}).get("displayName", ""), "email": (p or {}).get("mail") or (p or {}).get("userPrincipalName") or ""}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Paste a Microsoft Graph access token with Mail.ReadWrite, Mail.Send and Calendars.ReadWrite scope.",
    missing=["OAuth sign-in window", "attachments", "move / delete mail", "Teams meetings", "shared mailboxes"],
    actions={
        "list_messages": Action("GET", "/me/mailFolders/{folder}/messages", query=lambda a: {"$top": _int(a.get("max_results"), 20, 1, 100), "$select": "id,subject,from,toRecipients,receivedDateTime,bodyPreview", "$orderby": "receivedDateTime desc"},
                                pick=lambda p: {"messages": [{"id": m.get("id"), "subject": m.get("subject", ""), "from": (((m.get("from") or {}).get("emailAddress") or {}).get("address", "")), "received": m.get("receivedDateTime", ""), "preview": m.get("bodyPreview", "")} for m in ((p or {}).get("value") or [])]}),
        "read_message": Action("GET", "/me/messages/{id}", needs=("id",), query=lambda a: {"$select": "id,subject,from,toRecipients,receivedDateTime,body"}, pick=_graph_msg_pick),
        "send_message": Action("POST", "/me/sendMail", needs=("to", "subject", "body"), body=_graph_mail_body, pick=lambda p: {"accepted": True, "note": "Graph accepted the send (202). Verification reads Sent Items."}),
        "list_events": Action("GET", "/me/events", query=lambda a: {"$top": _int(a.get("max_results"), 20, 1, 100), "$select": "id,subject,start,end,location,webLink", "$orderby": "start/dateTime"},
                              pick=lambda p: {"events": [_outlook_event_pick(e) for e in ((p or {}).get("value") or [])]}),
        "create_event": Action("POST", "/me/events", needs=("subject", "start", "end"), body=_outlook_event_body, pick=_outlook_event_pick),
    },
    verifies={
        "send_message": _verify_outlook_send,
        "create_event": _readback("/me/events/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and (p or {}).get("subject") == a.get("subject")),
    },
)


# ---------- OneDrive (Microsoft Graph drive) ----------
def _od_item_pick(p: Any) -> dict[str, Any]:
    p = p if isinstance(p, dict) else {}
    return {"id": p.get("id"), "name": p.get("name", ""), "size": p.get("size"), "web_url": p.get("webUrl", ""), "is_folder": "folder" in p}


ONEDRIVE = ServiceSpec(
    id="onedrive", name="OneDrive", feature="G1", creds=("token",), base=GRAPH + "/me/drive",
    identity=Action("GET", "", query=lambda a: {"$select": "id,owner"}, pick=lambda p: {"owner": (((p or {}).get("owner") or {}).get("user") or {}).get("displayName", "")}),
    account=lambda r: str(r.get("owner") or "OneDrive"),
    auth_help="Paste a Microsoft Graph access token with Files.ReadWrite scope.",
    missing=["OAuth sign-in window", "share links", "move / delete", "create folder", "large upload sessions over 4 MB"],
    actions={
        "list_files": Action("GET", "/root/children", query=lambda a: {"$top": _int(a.get("max_results"), 50, 1, 200), "$select": "id,name,size,webUrl,folder,file"},
                             pick=lambda p: {"files": [_od_item_pick(f) for f in ((p or {}).get("value") or [])]}),
    },
)


def _od_upload(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    remote = str(args.get("path") or "").strip().strip("/")
    if not remote:
        raise ConnectorError("bad_request", "path is required: the OneDrive path, e.g. Documents/notes.txt.")
    data, _ = _local_file(str(args.get("local_path") or ""))
    if len(data) > 4_000_000:
        raise ConnectorError("too_large", "OneDrive simple upload is limited to 4 MB. Use the OneDrive app for larger files.")
    url = conn.render("/root:/{path|path}:/content", {"path": remote})
    resp = conn.fetch("PUT", url, body=RawBody(data, "application/octet-stream"), headers={"Content-Type": "application/octet-stream"})
    payload = resp.payload if isinstance(resp.payload, dict) else {}
    return {"id": payload.get("id"), "name": payload.get("name", remote.rsplit("/", 1)[-1]), "size": payload.get("size", len(data)), "path": remote}


def _od_download(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    remote = str(args.get("path") or "").strip().strip("/")
    if not remote:
        raise ConnectorError("bad_request", "path is required: the OneDrive path of the file.")
    url = conn.render("/root:/{path|path}:/content", {"path": remote})
    resp = conn.fetch("GET", url)
    return {"path": remote, **_save_bytes(args, _bytes_response(resp), remote.rsplit("/", 1)[-1])}


ONEDRIVE.custom = {"upload_file": _od_upload, "download_file": _od_download}
ONEDRIVE.verifies["upload_file"] = _readback("/root:/{path|path}", lambda p, a, e: (p or {}).get("id") == e.get("id") and int((p or {}).get("size") or -1) == int(e.get("size") or 0), query=lambda a: {"$select": "id,name,size"})
ONEDRIVE.verify_custom["download_file"] = lambda conn, a, e: _verify_saved(conn, a, e, "/root:/{path|path}", lambda p: (p or {}).get("size"), query=lambda args: {"$select": "id,size"})


# ---------- Dropbox ----------
DROPBOX = ServiceSpec(
    id="dropbox", name="Dropbox", feature="G1", creds=("token",), base="https://api.dropboxapi.com/2",
    identity=Action("POST", "/users/get_current_account", body=lambda a: None, pick=lambda p: {"name": ((p or {}).get("name") or {}).get("display_name", ""), "email": (p or {}).get("email", "")}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Paste a Dropbox API access token with files.metadata.read and files.content.write/read scope.",
    missing=["OAuth sign-in window", "shared links", "move / delete", "chunked uploads over 20 MB", "paper and team admin"],
    actions={
        "list_folder": Action("POST", "/files/list_folder", body=lambda a: {"path": str(a.get("path") or ""), "limit": _int(a.get("max_results"), 50, 1, 500)},
                              pick=lambda p: {"entries": [{"name": e.get("name"), "path": e.get("path_display") or e.get("path_lower"), "id": e.get("id"), "kind": e.get(".tag") or e.get("tag")} for e in ((p or {}).get("entries") or []) if isinstance(e, dict)]}),
        "search": Action("POST", "/files/search_v2", needs=("query",), body=lambda a: {"query": str(a.get("query")), "options": {"max_results": _int(a.get("max_results"), 20, 1, 100)}},
                         pick=lambda p: {"matches": [m.get("metadata", {}).get("metadata", {}) for m in ((p or {}).get("matches") or []) if isinstance(m, dict)]}),
    },
)


def _dbx_upload(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    remote = str(args.get("path") or "").strip()
    if not remote:
        raise ConnectorError("bad_request", "path is required: the Dropbox path, e.g. /notes/todo.txt.")
    if not remote.startswith("/"):
        remote = "/" + remote
    data, _ = _local_file(str(args.get("local_path") or ""))
    arg = json.dumps({"path": remote, "mode": "overwrite", "mute": False})
    url = conn.render("https://content.dropboxapi.com/2/files/upload", {})
    resp = conn.fetch("POST", url, body=RawBody(data, "application/octet-stream"), headers={"Content-Type": "application/octet-stream", "Dropbox-API-Arg": arg})
    payload = resp.payload if isinstance(resp.payload, dict) else {}
    return {"id": payload.get("id"), "name": payload.get("name"), "path": payload.get("path_display") or remote, "size": payload.get("size", len(data))}


def _dbx_download(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    remote = str(args.get("path") or "").strip()
    if not remote:
        raise ConnectorError("bad_request", "path is required: the Dropbox path of the file.")
    if not remote.startswith("/"):
        remote = "/" + remote
    arg = json.dumps({"path": remote})
    url = conn.render("https://content.dropboxapi.com/2/files/download", {})
    resp = conn.fetch("POST", url, headers={"Dropbox-API-Arg": arg})
    return {"path": remote, **_save_bytes(args, _bytes_response(resp), remote.rsplit("/", 1)[-1])}


def _dbx_size(payload: Any) -> int | None:
    try:
        return int((payload or {}).get("size"))
    except (TypeError, ValueError):
        return None


DROPBOX.actions["get_metadata"] = Action("POST", "/files/get_metadata", needs=("path",), body=lambda a: {"path": str(a.get("path"))}, pick=lambda p: {"id": (p or {}).get("id"), "name": (p or {}).get("name"), "size": (p or {}).get("size"), "path": (p or {}).get("path_display")})
DROPBOX.custom = {"upload_file": _dbx_upload, "download_file": _dbx_download}


def _dropbox_get_metadata_verify(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = conn.fetch("POST", conn.render("/files/get_metadata", {}), body={"path": str(args.get("path") or evidence.get("path") or "")}).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    ok = (payload or {}).get("id") == evidence.get("id") and int((payload or {}).get("size") or -1) == int(evidence.get("size") or 0)
    return {"verified": ok, "detail": "Dropbox metadata matches the upload." if ok else "Dropbox metadata does not match the upload."}


DROPBOX.verifies["upload_file"] = _dropbox_get_metadata_verify


def _dropbox_download_verify(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    target = Path(str(args.get("local_path") or "").strip()).expanduser()
    if not str(args.get("local_path") or "").strip() or not target.is_file():
        return {"verified": False, "detail": "The saved file was not found on disk."}
    try:
        payload = conn.fetch("POST", conn.render("/files/get_metadata", {}), body={"path": str(args.get("path") or evidence.get("path") or "")}).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    ok = _dbx_size(payload) == target.stat().st_size and target.stat().st_size > 0
    return {"verified": ok, "detail": "Saved file size matches Dropbox metadata." if ok else "Saved file size does not match Dropbox metadata."}


DROPBOX.verifies["upload_file"] = _dropbox_get_metadata_verify
DROPBOX.verify_custom["download_file"] = _dropbox_download_verify


# =====================================================================
# G2: chat and social (Discord, Teams, YouTube, Facebook Pages, LinkedIn, X)
# =====================================================================

def _graph_channel_note(note: Any) -> dict[str, Any]:
    return {"content": ((note or {}).get("body") or {}).get("content", ""), "id": (note or {}).get("id"), "from": (((note or {}).get("from") or {}).get("user") or {}).get("displayName", ""), "created": (note or {}).get("createdDateTime", "")}


DISCORD = ServiceSpec(
    id="discord", name="Discord", feature="G2", creds=("token",), base="https://discord.com/api/v10",
    headers=lambda c: {"Authorization": f"Bot {c.get('token', '')}"},
    identity=Action("GET", "/users/@me", pick=lambda p: {"username": (p or {}).get("username", ""), "id": (p or {}).get("id")}),
    account=lambda r: (str(r.get("username") or "") + ("#" + str(r.get("id")) if r.get("username") and r.get("id") else "")),
    auth_help="Paste a Discord bot token. Invite the bot to the server and give it Send Messages, Read Message History and View Channels.",
    missing=["OAuth sign-in", "direct messages", "reactions", "file attachments", "threads", "moderation"],
    actions={
        "list_guilds": Action("GET", "/users/@me/guilds", query=lambda a: {"limit": _int(a.get("limit"), 100, 1, 200)}, pick=lambda p: {"guilds": [{"id": g.get("id"), "name": g.get("name")} for g in (p if isinstance(p, list) else []) if isinstance(g, dict)]}),
        "list_channels": Action("GET", "/guilds/{guild_id}/channels", needs=("guild_id",), pick=lambda p: {"channels": [{"id": c.get("id"), "name": c.get("name"), "type": c.get("type")} for c in (p if isinstance(p, list) else []) if isinstance(c, dict)]}),
        "send_message": Action("POST", "/channels/{channel_id}/messages", needs=("channel_id", "text"), body=lambda a: {"content": str(a.get("text"))[:2000]},
                               pick=lambda p: {"id": (p or {}).get("id"), "channel_id": (p or {}).get("channel_id"), "text": (p or {}).get("content", "")}),
    },
    verifies={
        "send_message": _readback("/channels/{channel_id}/messages/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and str((p or {}).get("content") or "") == str(a.get("text") or "")[:2000] and str((p or {}).get("channel_id") or "") == str(a.get("channel_id") or "")),
    },
)


TEAMS = ServiceSpec(
    id="teams", name="Microsoft Teams", feature="G2", creds=("token",), base=GRAPH,
    identity=Action("GET", "/me", query=lambda a: {"$select": "displayName,userPrincipalName,mail"}, pick=lambda p: {"name": (p or {}).get("displayName", ""), "email": (p or {}).get("mail") or (p or {}).get("userPrincipalName") or ""}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Paste a Microsoft Graph access token with Team.ReadBasic.All, Channel.ReadBasic.All and ChannelMessage.Send scope.",
    missing=["OAuth sign-in window", "channel files", "replies and reactions", "mentions", "adaptive cards", "private chat messages"],
    actions={
        "list_teams": Action("GET", "/me/joinedTeams", query=lambda a: {"$top": _int(a.get("max_results"), 50, 1, 100), "$select": "id,displayName,description"}, pick=lambda p: {"teams": [{"id": t.get("id"), "name": t.get("displayName", ""), "description": t.get("description", "")} for t in ((p or {}).get("value") or [])]}),
        "list_channels": Action("GET", "/teams/{team_id}/channels", needs=("team_id",), query=lambda a: {"$select": "id,displayName,description"}, pick=lambda p: {"channels": [{"id": c.get("id"), "name": c.get("displayName", "")} for c in ((p or {}).get("value") or [])]}),
        "send_message": Action("POST", "/teams/{team_id}/channels/{channel_id}/messages", needs=("team_id", "channel_id", "text"), body=lambda a: {"body": {"content": str(a.get("text"))}}, pick=lambda p: {"id": (p or {}).get("id"), "text": ((p or {}).get("body") or {}).get("content", "")}),
    },
    verifies={
        "send_message": lambda conn, a, e: _teams_verify(conn, a, e),
    },
)


def _teams_verify(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    mid = str(evidence.get("id") or "")
    if not mid:
        return {"verified": False, "detail": "No message id to read back."}
    try:
        payload = conn.fetch("GET", conn.render("/teams/{team_id}/channels/{channel_id}/messages/{id}", {**args, "id": mid})).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    ok = str((payload or {}).get("id") or "") == mid and str(((payload or {}).get("body") or {}).get("content") or "") == str(args.get("text") or "")
    return {"verified": ok, "detail": "Channel message read back from Teams." if ok else "The channel message read-back does not match."}


YOUTUBE = ServiceSpec(
    id="youtube", name="YouTube", feature="G2", creds=("token",), base="https://www.googleapis.com/youtube/v3",
    identity=Action("GET", "/channels", query=lambda a: {"part": "snippet,contentDetails", "mine": "true"}, pick=lambda p: {"id": ((p or {}).get("items") or [{}])[0].get("id", ""), "title": ((((p or {}).get("items") or [{}])[0].get("snippet") or {}).get("title") or ""), "uploads": ((((p or {}).get("items") or [{}])[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")}),
    account=lambda r: str(r.get("title") or r.get("id") or ""),
    auth_help="Paste a Google OAuth access token for the YouTube Data API v3 (youtube.readonly is enough for the read actions).",
    missing=["OAuth sign-in window", "uploads and edits", "comments", "playlists changes", "live chat", "analytics"],
    actions={
        "search": Action("GET", "/search", needs=("query",), query=lambda a: {"part": "snippet", "q": str(a.get("query")), "type": "video", "maxResults": _int(a.get("max_results"), 10, 1, 25)},
                         pick=lambda p: {"results": [{"video_id": ((i.get("id") or {}).get("videoId")), "title": ((i.get("snippet") or {}).get("title", "")), "channel": ((i.get("snippet") or {}).get("channelTitle", "")), "published": ((i.get("snippet") or {}).get("publishedAt", ""))} for i in ((p or {}).get("items") or []) if isinstance(i, dict)]}),
        "video_info": Action("GET", "/videos", needs=("video_id",), query=lambda a: {"part": "snippet,statistics,status", "id": str(a.get("video_id"))},
                             pick=lambda p: {"video": (lambda i: {"id": i.get("id"), "title": (i.get("snippet") or {}).get("title", ""), "channel": (i.get("snippet") or {}).get("channelTitle", ""), "views": (i.get("statistics") or {}).get("viewCount"), "likes": (i.get("statistics") or {}).get("likeCount")})(((p or {}).get("items") or [{}])[0] if ((p or {}).get("items") or []) else {})}),
        "list_playlist_items": Action("GET", "/playlistItems", needs=("playlist_id",), query=lambda a: {"part": "snippet,contentDetails", "playlistId": str(a.get("playlist_id")), "maxResults": _int(a.get("max_results"), 25, 1, 50)},
                                      pick=lambda p: {"items": [{"video_id": ((i.get("contentDetails") or {}).get("videoId")), "title": ((i.get("snippet") or {}).get("title", "")), "position": ((i.get("snippet") or {}).get("position"))} for i in ((p or {}).get("items") or []) if isinstance(i, dict)]}),
    },
)


def _fb_id(payload: Any) -> str:
    return str((payload or {}).get("id") or "")


FACEBOOK = ServiceSpec(
    id="facebook", name="Facebook Pages", feature="G2", creds=("token",), base="https://graph.facebook.com/v21.0",
    identity=Action("GET", "/me", query=lambda a: {"fields": "id,name"}, pick=lambda p: {"id": (p or {}).get("id", ""), "name": (p or {}).get("name", "")}),
    account=lambda r: str(r.get("name") or r.get("id") or ""),
    auth_help="Paste a Facebook Page access token (Graph API) with pages_manage_posts and pages_read_engagement scope.",
    missing=["OAuth sign-in window", "comments", "photos and media posts", "scheduled posts", "insights", "Messenger"],
    actions={
        "list_posts": Action("GET", "/{page_id}/posts", query=lambda a: {"fields": "id,message,created_time,permalink_url", "limit": _int(a.get("max_results"), 20, 1, 100)},
                             pick=lambda p: {"posts": [{"id": x.get("id"), "message": x.get("message", ""), "created": x.get("created_time", ""), "url": x.get("permalink_url", "")} for x in ((p or {}).get("data") or [])]}),
        "create_post": Action("POST", "/{page_id}/feed", needs=("page_id", "message"), body=lambda a: {"message": str(a.get("message"))}, pick=lambda p: {"id": _fb_id(p), "page_id": str(p.get("id") or "").split("_")[0]}),
    },
    verifies={
        "create_post": _readback("/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and (p or {}).get("message") == a.get("message"), query=lambda a: {"fields": "id,message"}),
    },
)


def _x_pick(p: Any) -> dict[str, Any]:
    return {k: v for k, v in ((p or {}).get("data") or {}).items() if k in ("id", "text", "author_id", "created_at")} if isinstance(p, dict) else {}


X = ServiceSpec(
    id="x", name="X (Twitter)", feature="G2", creds=("token",), base="https://api.x.com/2",
    identity=Action("GET", "/users/me", pick=lambda p: {"id": ((p or {}).get("data") or {}).get("id", ""), "username": ((p or {}).get("data") or {}).get("username", ""), "name": ((p or {}).get("data") or {}).get("name", "")}),
    account=lambda r: str(r.get("username") or r.get("name") or ""),
    auth_help="Paste an X OAuth 2.0 user access token with tweet.read, tweet.write, users.read and offline.access scope.",
    missing=["OAuth sign-in window", "media upload", "threads", "likes and reposts", "delete", "direct messages"],
    actions={
        "post_tweet": Action("POST", "/tweets", needs=("text",), body=lambda a: {"text": str(a.get("text"))[:280]}, pick=_x_pick),
        "get_tweet": Action("GET", "/tweets/{id}", needs=("id",), query=lambda a: {"tweet.fields": "text,author_id,created_at"}, pick=_x_pick),
        "search_recent": Action("GET", "/tweets/search/recent", needs=("query",), query=lambda a: {"query": str(a.get("query")), "max_results": _int(a.get("max_results"), 10, 10, 100), "tweet.fields": "text,author_id,created_at"},
                                pick=lambda p: {"tweets": list(_x_pick({"data": t}) for t in ((p or {}).get("data") or []) if isinstance(t, dict))}),
    },
    verifies={
        "post_tweet": _readback("/tweets/{id}", lambda p, a, e: str(((p or {}).get("data") or {}).get("id") or "") == str(e.get("id") or "") and ((p or {}).get("data") or {}).get("text") == str(a.get("text") or "")[:280], query=lambda a: {"tweet.fields": "text"}),
    },
)


LINKEDIN = ServiceSpec(
    id="linkedin", name="LinkedIn", feature="G2", creds=("token",), base="https://api.linkedin.com/v2",
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}", "X-Restli-Protocol-Version": "2.0.0", "LinkedIn-Version": "202410"},
    identity=Action("GET", "/userinfo", pick=lambda p: {"sub": (p or {}).get("sub", ""), "name": (p or {}).get("name", ""), "email": (p or {}).get("email", "")}),
    account=lambda r: str(r.get("name") or r.get("email") or r.get("sub") or ""),
    auth_help="Paste a LinkedIn OAuth 2.0 member access token with openid, profile and w_member_social scope. The person URN is read from /userinfo (sub).",
    missing=["OAuth sign-in window", "images and documents", "comments and reactions", "company page posts", "messaging", "delete"],
    actions={
        "get_profile": Action("GET", "/userinfo", pick=lambda p: {"sub": (p or {}).get("sub", ""), "name": (p or {}).get("name", ""), "email": (p or {}).get("email", ""), "picture": (p or {}).get("picture", "")}),
    },
)


def _linkedin_body(args: dict[str, Any], sub: str) -> dict[str, Any]:
    return {
        "author": f"urn:li:person:{sub}",
        "lifecycleState": "PUBLISHED",
        "specificContent": {"com.linkedin.ugc.ShareContent": {"shareCommentary": {"text": str(args.get("text"))[:3000]}, "shareMediaCategory": "NONE"}},
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": str(args.get("visibility") or "PUBLIC").upper()},
    }


def _linkedin_create_post(conn: RestConnector, args: dict[str, Any]) -> dict[str, Any]:
    if not str(args.get("text") or "").strip():
        raise ConnectorError("bad_request", "text is required for the post.")
    sub = str(conn._creds.get("sub") or "").strip()
    if not sub:
        info = conn._run_identity()
        sub = str(info.get("sub") or conn._creds.get("sub") or "")
        if sub:
            conn._creds["sub"] = sub
    if not sub:
        raise ConnectorError("bad_request", "The LinkedIn member id (sub) is not known. Connect again to read /userinfo.")
    resp = conn.fetch("POST", conn.render("/ugcPosts", {}), body=_linkedin_body(args, sub))
    payload = resp.payload if isinstance(resp.payload, dict) else {}
    post_id = str(payload.get("id") or _header(resp, "x-restli-id") or "")
    if not post_id:
        raise ConnectorError("api_error", "LinkedIn accepted the request but returned no post id, so the result cannot be read back.")
    return {"id": post_id, "text": str(args.get("text"))[:3000]}


def _linkedin_verify_post(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    pid = str(evidence.get("id") or "")
    if not pid:
        return {"verified": False, "detail": "No post id to read back."}
    try:
        # The post URN contains ':' which must stay unencoded in the REST path.
        payload = conn.fetch("GET", f"https://api.linkedin.com/rest/posts/{pid}").payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    comment = ((((payload or {}).get("specificContent") or {}).get("com.linkedin.ugc.ShareContent") or {}).get("shareCommentary") or {}).get("text") or (payload or {}).get("commentary", "")
    ok = str((payload or {}).get("id") or "") == pid and str(args.get("text") or "")[:3000] in str(comment)
    return {"verified": ok, "detail": "Post read back from LinkedIn." if ok else "The post read-back does not match."}


LINKEDIN.custom = {"create_post": _linkedin_create_post}
LINKEDIN.verify_custom["create_post"] = _linkedin_verify_post


# =====================================================================
# G3: business services
# =====================================================================

SHOPIFY = ServiceSpec(
    id="shopify", name="Shopify", feature="G3", creds=("shop", "token"), base="https://{shop}.myshopify.com/admin/api/2024-10",
    headers=lambda c: {"X-Shopify-Access-Token": c.get("token", "")},
    identity=Action("GET", "/shop.json", pick=lambda p: {"name": ((p or {}).get("shop") or {}).get("name", ""), "domain": ((p or {}).get("shop") or {}).get("myshopify_domain", "")}),
    account=lambda r: str(r.get("domain") or r.get("name") or ""),
    auth_help="Enter shop=<your-store-handle> and token=<Admin API access token from a custom app>.",
    missing=["OAuth install flow", "webhooks", "fulfilments", "inventory levels", "refunds", "customer edits"],
    actions={
        "list_products": Action("GET", "/products.json", query=lambda a: {"limit": _int(a.get("limit"), 20, 1, 250)}, pick=lambda p: {"products": [{"id": x.get("id"), "title": x.get("title", ""), "status": x.get("status", ""), "price": ((x.get("variants") or [{}])[0] or {}).get("price")} for x in ((p or {}).get("products") or [])]}),
        "get_product": Action("GET", "/products/{id}.json", needs=("id",), pick=lambda p: {"product": (p or {}).get("product")}),
        "list_orders": Action("GET", "/orders.json", query=lambda a: {"status": str(a.get("status") or "any"), "limit": _int(a.get("limit"), 20, 1, 250)},
                              pick=lambda p: {"orders": [{"id": x.get("id"), "name": x.get("name", ""), "total_price": x.get("total_price"), "financial_status": x.get("financial_status", ""), "created_at": x.get("created_at", "")} for x in ((p or {}).get("orders") or [])]}),
        "get_order": Action("GET", "/orders/{id}.json", needs=("id",), pick=lambda p: {"order": (p or {}).get("order")}),
        "create_product": Action("POST", "/products.json", needs=("title",), body=lambda a: {"product": {k: v for k, v in {"title": str(a.get("title")), "body_html": a.get("body_html"), "vendor": a.get("vendor")}.items() if v is not None}},
                                 pick=lambda p: {"id": ((p or {}).get("product") or {}).get("id"), "title": ((p or {}).get("product") or {}).get("title", ""), "status": ((p or {}).get("product") or {}).get("status", "")}),
    },
    verifies={
        "create_product": _readback("/products/{id}.json", lambda p, a, e: ((p or {}).get("product") or {}).get("id") == e.get("id") and ((p or {}).get("product") or {}).get("title") == a.get("title")),
    },
)


def _wc_auth(creds: dict[str, Any]) -> dict[str, str]:
    basic = base64.b64encode(f"{creds.get('consumer_key', '')}:{creds.get('consumer_secret', '')}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {basic}"}


WOOCOMMERCE = ServiceSpec(
    id="woocommerce", name="WooCommerce", feature="G3", creds=("store_url", "consumer_key", "consumer_secret"), base="{store_url}/wp-json/wc/v3",
    headers=_wc_auth,
    identity=Action("GET", "/products", query=lambda a: {"per_page": 1}, pick=lambda p: {"count": len(p) if isinstance(p, list) else 0}),
    account=lambda r: "",
    auth_help="Enter store_url=https://your-shop.example, consumer_key=ck_... and consumer_secret=cs_... from WooCommerce > Settings > Advanced > REST API.",
    missing=["OAuth 1.0 sign-in", "media upload", "refunds", "shipping labels", "subscriptions", "coupons"],
    actions={
        "list_products": Action("GET", "/products", query=lambda a: {"search": a.get("search"), "per_page": _int(a.get("per_page"), 20, 1, 100)}, pick=lambda p: {"products": [{"id": x.get("id"), "name": x.get("name", ""), "price": x.get("price", ""), "stock_status": x.get("stock_status", "")} for x in (p if isinstance(p, list) else []) if isinstance(x, dict)]}),
        "get_product": Action("GET", "/products/{id}", needs=("id",), pick=lambda p: {"product": p if isinstance(p, dict) else {}}),
        "list_orders": Action("GET", "/orders", query=lambda a: {"status": a.get("status"), "per_page": _int(a.get("per_page"), 20, 1, 100)}, pick=lambda p: {"orders": [{"id": x.get("id"), "number": x.get("number", ""), "status": x.get("status", ""), "total": x.get("total", ""), "currency": x.get("currency", "")} for x in (p if isinstance(p, list) else []) if isinstance(x, dict)]}),
        "create_product": Action("POST", "/products", needs=("name",), body=lambda a: {k: v for k, v in {"name": str(a.get("name")), "type": str(a.get("type") or "simple"), "regular_price": a.get("regular_price"), "description": a.get("description")}.items() if v is not None},
                                 pick=lambda p: {"id": (p or {}).get("id"), "name": (p or {}).get("name", ""), "status": (p or {}).get("status", "")}),
    },
    verifies={
        "create_product": _readback("/products/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and (p or {}).get("name") == a.get("name")),
    },
)


STRIPE = ServiceSpec(
    id="stripe", name="Stripe", feature="G3", creds=("token",), base="https://api.stripe.com/v1",
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}"},
    identity=Action("GET", "/account", pick=lambda p: {"id": (p or {}).get("id", ""), "name": (((p or {}).get("settings") or {}).get("dashboard") or {}).get("display_name") or ((p or {}).get("business_profile") or {}).get("name", "") or (p or {}).get("email", "")}),
    account=lambda r: str(r.get("name") or r.get("id") or ""),
    auth_help="Paste a Stripe secret key (sk_live_... or a restricted key with Customers, Charges and Payment Links access).",
    missing=["OAuth Stripe Connect", "refunds", "subscriptions", "payouts management", "webhooks"],
    actions={
        "list_customers": Action("GET", "/customers", query=lambda a: {"limit": _int(a.get("limit"), 10, 1, 100), "email": a.get("email")}, pick=lambda p: {"customers": [{"id": x.get("id"), "name": x.get("name", ""), "email": x.get("email", ""), "created": x.get("created")} for x in ((p or {}).get("data") or [])]}),
        "list_charges": Action("GET", "/charges", query=lambda a: {"limit": _int(a.get("limit"), 10, 1, 100)}, pick=lambda p: {"charges": [{"id": x.get("id"), "amount": x.get("amount"), "currency": x.get("currency"), "status": x.get("status"), "paid": x.get("paid")} for x in ((p or {}).get("data") or [])]}),
        "create_customer": Action("POST", "/customers", needs=("email",), body=lambda a: {k: v for k, v in {"email": str(a.get("email")), "name": a.get("name"), "description": a.get("description")}.items() if v is not None},
                                  pick=lambda p: {"id": (p or {}).get("id"), "email": (p or {}).get("email", ""), "name": (p or {}).get("name", "")}),
        "create_payment_link": Action("POST", "/payment_links", needs=("price_id",), body=lambda a: {"line_items": [{"price": str(a.get("price_id")), "quantity": _int(a.get("quantity"), 1, 1, 999)}]},
                                      pick=lambda p: {"id": (p or {}).get("id"), "url": (p or {}).get("url", ""), "active": (p or {}).get("active")}),
    },
    verifies={
        "create_customer": _readback("/customers/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and (p or {}).get("email") == a.get("email")),
        "create_payment_link": _readback("/payment_links/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and bool((p or {}).get("url"))),
    },
)


def _paypal_base(creds: dict[str, Any]) -> str:
    return "https://api-m.sandbox.paypal.com" if _truthy(creds.get("sandbox")) else "https://api-m.paypal.com"


PAYPAL = ServiceSpec(
    id="paypal", name="PayPal", feature="G3", creds=("client_id", "client_secret"), optional=("sandbox",), base=_paypal_base,
    oauth=OAuthClient(url="{base}/v1/oauth2/token"),
    identity=Action("GET", "/v1/identity/oauth2/userinfo", query=lambda a: {"schema": "paypalv1.1"}, pick=lambda p: {"name": (p or {}).get("name", ""), "email": (p or {}).get("emails", [{}])[0].get("value", "") if isinstance((p or {}).get("emails"), list) and (p or {}).get("emails") else (p or {}).get("user_id", "")}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Enter client_id and client_secret from a PayPal REST app. Add sandbox=1 to use the sandbox endpoint.",
    missing=["OAuth sign-in window", "capture / refund", "subscriptions", "payouts", "disputes"],
    actions={
        "get_order": Action("GET", "/v2/checkout/orders/{id}", needs=("id",), pick=lambda p: {"id": (p or {}).get("id"), "status": (p or {}).get("status", ""), "amount": ((((p or {}).get("purchase_units") or [{}])[0].get("amount") or {}).get("value"))}),
        "create_order": Action("POST", "/v2/checkout/orders", needs=("amount",), body=lambda a: {"intent": "CAPTURE", "purchase_units": [{"amount": {"currency_code": str(a.get("currency") or "USD").upper(), "value": str(a.get("amount"))}, **({"description": str(a["description"])} if a.get("description") else {})}]},
                               pick=lambda p: {"id": (p or {}).get("id"), "status": (p or {}).get("status", ""), "approve_url": next((l.get("href") for l in ((p or {}).get("links") or []) if l.get("rel") == "approve"), "")}),
        "list_transactions": Action("GET", "/v1/reporting/transactions", needs=("start_date", "end_date"), query=lambda a: {"start_date": str(a.get("start_date")), "end_date": str(a.get("end_date")), "transaction_status": a.get("status") or "S"},
                                    pick=lambda p: {"transactions": p.get("transaction_details") or []}),
    },
    verifies={
        "create_order": _readback("/v2/checkout/orders/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and str((p or {}).get("status") or "") in ("CREATED", "APPROVED", "COMPLETED")),
    },
)


QUICKBOOKS = ServiceSpec(
    id="quickbooks", name="QuickBooks", feature="G3", creds=("token", "realm_id"), base=lambda c: (c.get("base_url") or "https://quickbooks.api.intuit.com").rstrip("/"),
    optional=("base_url",),
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}", "Accept": "application/json"},
    identity=Action("GET", "/v3/company/{realm_id}/companyinfo/{realm_id}", pick=lambda p: {"name": (((p or {}).get("CompanyInfo") or {}).get("CompanyName") or ""), "realm": (((p or {}).get("CompanyInfo") or {}).get("Id") or "")}),
    account=lambda r: str(r.get("name") or r.get("realm") or ""),
    auth_help="Enter token=<Intuit OAuth access token> and realm_id=<company id>. Optional base_url for the sandbox (https://sandbox-quickbooks.api.intuit.com).",
    missing=["OAuth sign-in window", "token refresh", "payments and refunds", "invoice PDF email send", "reports"],
    actions={
        "query": Action("GET", "/v3/company/{realm_id}/query", needs=("sql",), query=lambda a: {"query": _select_only(a.get("sql"))},
                        pick=lambda p: {"rows": (((p or {}).get("QueryResponse") or {}))}),
        "list_customers": Action("GET", "/v3/company/{realm_id}/query", query=lambda a: {"query": f"select * from Customer maxresults {_int(a.get('max_results'), 20, 1, 100)}"},
                                 pick=lambda p: {"customers": [{"id": c.get("Id"), "name": c.get("DisplayName", ""), "email": ((c.get("PrimaryEmailAddr") or {}).get("Address", ""))} for c in (((p or {}).get("QueryResponse") or {}).get("Customer") or [])]}),
        "create_invoice": Action("POST", "/v3/company/{realm_id}/invoice", needs=("customer_id", "lines"),
                                 body=lambda a: {"CustomerRef": {"value": str(a.get("customer_id"))}, "Line": [{"DetailType": "SalesItemLineDetail", "Amount": float(x.get("amount") or 0), "Description": str(x.get("description") or "Service"), "SalesItemLineDetail": {"Qty": 1}} for x in _invoice_lines(a.get("lines"))]},
                                 pick=lambda p: {"id": ((p or {}).get("Invoice") or {}).get("Id"), "doc_number": ((p or {}).get("Invoice") or {}).get("DocNumber"), "total": ((p or {}).get("Invoice") or {}).get("TotalAmt")}),
        "get_invoice": Action("GET", "/v3/company/{realm_id}/invoice/{id}", needs=("id",), pick=lambda p: {"invoice": (p or {}).get("Invoice") or {}}),
    },
    verifies={
        "create_invoice": _readback("/v3/company/{realm_id}/invoice/{id}", lambda p, a, e: str(((p or {}).get("Invoice") or {}).get("Id") or "") == str(e.get("id") or "") and abs(float(((p or {}).get("Invoice") or {}).get("TotalAmt") or 0) - sum(float(x.get("amount") or 0) for x in _invoice_lines(a.get("lines")))) < 0.01),
    },
)


def _select_only(sql: Any) -> str:
    text = " ".join(str(sql or "").split())
    if not text.lower().startswith("select "):
        raise ConnectorError("bad_request", "Only SELECT queries are allowed on QuickBooks.")
    for word in ("insert ", "update ", "delete ", "drop ", "alter ", "truncate "):
        if word in (" " + text.lower() + " "):
            raise ConnectorError("bad_request", "Only SELECT queries are allowed on QuickBooks.")
    return text[:2000]


def _invoice_lines(lines: Any) -> list[dict[str, Any]]:
    if isinstance(lines, str):
        try:
            lines = json.loads(lines)
        except ValueError as exc:
            raise ConnectorError("bad_request", "lines must be a list of {description, amount}.") from exc
    if not isinstance(lines, list) or not lines:
        raise ConnectorError("bad_request", "lines must be a non-empty list of {description, amount}.")
    out = []
    for item in lines[:100]:
        if not isinstance(item, dict):
            raise ConnectorError("bad_request", "Each invoice line needs description and amount.")
        try:
            amount = float(item.get("amount") or 0)
        except (TypeError, ValueError) as exc:
            raise ConnectorError("bad_request", "Each invoice line amount must be a number.") from exc
        if amount <= 0:
            raise ConnectorError("bad_request", "Each invoice line amount must be greater than zero.")
        out.append({"description": str(item.get("description") or "Service")[:500], "amount": amount})
    return out


HUBSPOT = ServiceSpec(
    id="hubspot", name="HubSpot", feature="G3", creds=("token",), base="https://api.hubapi.com",
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}"},
    identity=Action("GET", "/crm/v3/objects/contacts", query=lambda a: {"limit": 1}, pick=lambda p: {"count": (p or {}).get("total")}),
    account=lambda r: "",
    auth_help="Paste a HubSpot private app access token with crm.objects.contacts.read/write and crm.objects.deals.read/write scope.",
    missing=["OAuth sign-in window", "companies and tickets", "pipelines moves", "email sends", "workflows"],
    actions={
        "list_contacts": Action("GET", "/crm/v3/objects/contacts", query=lambda a: {"limit": _int(a.get("limit"), 20, 1, 100), "properties": "email,firstname,lastname,phone"},
                                pick=lambda p: {"contacts": [{"id": x.get("id"), "properties": x.get("properties") or {}} for x in ((p or {}).get("results") or [])]}),
        "search_contacts": Action("POST", "/crm/v3/objects/contacts/search", needs=("query",),
                                  body=lambda a: {"filterGroups": [{"filters": [{"propertyName": prop, "operator": "CONTAINS_TOKEN", "value": str(a.get("query"))}]} for prop in ("email", "firstname", "lastname")], "limit": _int(a.get("limit"), 20, 1, 100), "properties": ["email", "firstname", "lastname", "phone"]},
                                  pick=lambda p: {"contacts": [{"id": x.get("id"), "properties": x.get("properties") or {}} for x in ((p or {}).get("results") or [])]}),
        "create_contact": Action("POST", "/crm/v3/objects/contacts", needs=("email",), body=lambda a: {"properties": {k: str(v) for k, v in {"email": a.get("email"), "firstname": a.get("firstname"), "lastname": a.get("lastname"), "phone": a.get("phone")}.items() if v is not None}},
                                 pick=lambda p: {"id": (p or {}).get("id"), "properties": (p or {}).get("properties") or {}}),
        "create_deal": Action("POST", "/crm/v3/objects/deals", needs=("name",), body=lambda a: {"properties": {k: str(v) for k, v in {"dealname": a.get("name"), "amount": a.get("amount"), "dealstage": a.get("stage"), "pipeline": a.get("pipeline")}.items() if v is not None}},
                              pick=lambda p: {"id": (p or {}).get("id"), "properties": (p or {}).get("properties") or {}}),
    },
    verifies={
        "create_contact": _readback("/crm/v3/objects/contacts/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and str(((p or {}).get("properties") or {}).get("email") or "").lower() == str(a.get("email") or "").lower(), query=lambda a: {"properties": "email"}),
        "create_deal": _readback("/crm/v3/objects/deals/{id}", lambda p, a, e: (p or {}).get("id") == e.get("id") and str(((p or {}).get("properties") or {}).get("dealname") or "") == str(a.get("name") or ""), query=lambda a: {"properties": "dealname"}),
    },
)


ZOHO = ServiceSpec(
    id="zoho", name="Zoho CRM", feature="G3", creds=("token",), base="{api_domain}/crm/v2",
    optional=("api_domain",), defaults={"api_domain": "https://www.zohoapis.com"},
    headers=lambda c: {"Authorization": f"Zoho-oauthtoken {c.get('token', '')}"},
    identity=Action("GET", "/users", query=lambda a: {"type": "CurrentUser"}, pick=lambda p: {"name": ((((p or {}).get("users") or [{}])[0] or {}).get("full_name") or ""), "email": ((((p or {}).get("users") or [{}])[0] or {}).get("email") or "")}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Paste a Zoho OAuth access token with ZohoCRM.modules.leads/contacts scope. Optional api_domain (default https://www.zohoapis.com; use https://www.zohoapis.eu for the EU data centre).",
    missing=["OAuth sign-in window", "token refresh", "deals and quotes", "bulk update", "workflow triggers", "attachments"],
    actions={
        "list_leads": Action("GET", "/Leads", query=lambda a: {"per_page": _int(a.get("per_page"), 20, 1, 100)}, pick=lambda p: {"leads": [{"id": x.get("id"), "last_name": x.get("Last_Name", ""), "company": x.get("Company", ""), "email": x.get("Email", ""), "status": x.get("Lead_Status", "")} for x in ((p or {}).get("data") or [])]}),
        "create_lead": Action("POST", "/Leads", needs=("last_name", "company"), body=lambda a: {"data": [{k: str(v) for k, v in {"Last_Name": a.get("last_name"), "Company": a.get("company"), "Email": a.get("email"), "Phone": a.get("phone"), "Lead_Source": a.get("source")}.items() if v is not None}]},
                              pick=lambda p: {"id": ((((p or {}).get("data") or [{}])[0].get("details") or {}).get("id")), "code": ((((p or {}).get("data") or [{}])[0] or {}).get("code")), "status": ((((p or {}).get("data") or [{}])[0] or {}).get("status"))}),
        "list_contacts": Action("GET", "/Contacts", query=lambda a: {"per_page": _int(a.get("per_page"), 20, 1, 100)}, pick=lambda p: {"contacts": [{"id": x.get("id"), "last_name": x.get("Last_Name", ""), "email": x.get("Email", ""), "account": x.get("Account_Name", {}).get("name") if isinstance(x.get("Account_Name"), dict) else ""} for x in ((p or {}).get("data") or [])]}),
        "get_lead": Action("GET", "/Leads/{id}", needs=("id",), pick=lambda p: {"lead": ((p or {}).get("data") or [{}])[0]}),
    },
    verifies={
        "create_lead": lambda conn, a, e: _zoho_verify(conn, a, e),
    },
)


def _zoho_verify(conn: RestConnector, args: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    lid = str(evidence.get("id") or "")
    if not lid:
        return {"verified": False, "detail": "Zoho did not return a record id to read back."}
    try:
        payload = conn.fetch("GET", conn.render("/Leads/{id}", {"id": lid})).payload
    except ConnectorError as exc:
        return {"verified": False, "detail": "Read-back failed: " + conn._scrub(exc.message)}
    lead = ((payload or {}).get("data") or [{}])[0] if isinstance(payload, dict) else {}
    ok = str(lead.get("id") or "") == lid and lead.get("Last_Name") == args.get("last_name") and lead.get("Company") == args.get("company")
    return {"verified": ok, "detail": "Lead read back from Zoho CRM." if ok else "The lead read-back does not match."}


SALESFORCE = ServiceSpec(
    id="salesforce", name="Salesforce", feature="G3", creds=("token", "instance_url"), base="{instance_url}",
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}"},
    identity=Action("GET", "/services/data/v60.0/limits", pick=lambda p: {"name": (p or {}).get("DailyApiRequests", {}).get("Max", "") if isinstance(p, dict) else ""}),
    account=lambda r: "",
    auth_help="Enter token=<Salesforce access token> and instance_url=https://your-domain.my.salesforce.com.",
    missing=["OAuth sign-in window", "token refresh", "update / delete records", "bulk API", "reports", "Chatter"],
    actions={
        "query": Action("GET", "/services/data/v60.0/query", needs=("soql",), query=lambda a: {"q": _soql_only(a.get("soql"))}, pick=lambda p: {"records": ((p or {}).get("records") or []), "total": (p or {}).get("totalSize")}),
        "create_lead": Action("POST", "/services/data/v60.0/sobjects/Lead", needs=("last_name", "company"), body=lambda a: {k: str(v) for k, v in {"LastName": a.get("last_name"), "Company": a.get("company"), "Email": a.get("email"), "Phone": a.get("phone")}.items() if v is not None},
                              pick=lambda p: {"id": (p or {}).get("id"), "success": bool((p or {}).get("success"))}),
        "get_lead": Action("GET", "/services/data/v60.0/sobjects/Lead/{id}", needs=("id",), pick=lambda p: {"lead": {k: (p or {}).get(k) for k in ("Id", "LastName", "Company", "Email", "Phone")} if isinstance(p, dict) else {}}),
        "get_record": Action("GET", "/services/data/v60.0/sobjects/{object}/{id}", needs=("object", "id"), pick=lambda p: {"record": p if isinstance(p, dict) else {}}),
    },
    verifies={
        "create_lead": _readback("/services/data/v60.0/sobjects/Lead/{id}", lambda p, a, e: str((p or {}).get("Id") or "") == str(e.get("id") or "") and (p or {}).get("LastName") == a.get("last_name") and (p or {}).get("Company") == a.get("company")),
    },
)


def _soql_only(soql: Any) -> str:
    text = " ".join(str(soql or "").split())
    if not text.lower().startswith("select "):
        raise ConnectorError("bad_request", "Only SELECT SOQL queries are allowed on Salesforce.")
    for word in ("insert ", "update ", "delete ", "upsert ", "merge "):
        if word in (" " + text.lower() + " "):
            raise ConnectorError("bad_request", "Only SELECT SOQL queries are allowed on Salesforce.")
    return text[:2000]


ASANA = ServiceSpec(
    id="asana", name="Asana", feature="G3", creds=("token",), base="https://app.asana.com/api/1.0",
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}"},
    identity=Action("GET", "/users/me", pick=lambda p: {"name": ((p or {}).get("data") or {}).get("name", ""), "email": ((p or {}).get("data") or {}).get("email", ""), "gid": ((p or {}).get("data") or {}).get("gid", "")}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Paste an Asana personal access token (Developer console > Create new token).",
    missing=["OAuth sign-in window", "comments", "attachments", "subtasks and dependencies", "portfolio goals", "update / delete tasks"],
    actions={
        "list_workspaces": Action("GET", "/workspaces", query=lambda a: {"limit": 100}, pick=lambda p: {"workspaces": [{"gid": w.get("gid"), "name": w.get("name", "")} for w in ((p or {}).get("data") or [])]}),
        "list_projects": Action("GET", "/projects", needs=("workspace",), query=lambda a: {"workspace": str(a.get("workspace")), "limit": _int(a.get("max_results"), 50, 1, 100)}, pick=lambda p: {"projects": [{"gid": x.get("gid"), "name": x.get("name", "")} for x in ((p or {}).get("data") or [])]}),
        "list_tasks": Action("GET", "/tasks", needs=("project",), query=lambda a: {"project": str(a.get("project")), "limit": _int(a.get("max_results"), 50, 1, 100)},
                             pick=lambda p: {"tasks": [{"gid": t.get("gid"), "name": t.get("name", ""), "completed": t.get("completed")} for t in ((p or {}).get("data") or [])]}),
        "create_task": Action("POST", "/tasks", needs=("project", "name"),
                              body=lambda a: {"data": {k: v for k, v in {"name": str(a.get("name")), "projects": [str(a.get("project"))], "notes": a.get("notes"), "due_on": a.get("due_on"), "assignee": a.get("assignee")}.items() if v is not None}},
                              pick=lambda p: {"gid": ((p or {}).get("data") or {}).get("gid"), "name": ((p or {}).get("data") or {}).get("name", "")}),
        "get_task": Action("GET", "/tasks/{gid}", needs=("gid",), pick=lambda p: {"task": (p or {}).get("data") or {}}),
    },
    verifies={
        "create_task": _readback("/tasks/{gid}", lambda p, a, e: ((p or {}).get("data") or {}).get("gid") == e.get("gid") and ((p or {}).get("data") or {}).get("name") == a.get("name"), query=lambda a: {"opt_fields": "name,completed,due_on,projects"}),
    },
)


def _jira_auth(creds: dict[str, Any]) -> dict[str, str]:
    basic = base64.b64encode(f"{creds.get('email', '')}:{creds.get('token', '')}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {basic}"}


def _jira_adf(text: str) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text[:8000]}]}]}


JIRA = ServiceSpec(
    id="jira", name="Jira", feature="G3", creds=("base_url", "email", "token"), base="{base_url}/rest/api/3",
    headers=_jira_auth,
    identity=Action("GET", "/myself", pick=lambda p: {"name": (p or {}).get("displayName", ""), "email": (p or {}).get("emailAddress", "")}),
    account=lambda r: str(r.get("email") or r.get("name") or ""),
    auth_help="Enter base_url=https://your-site.atlassian.net, email=<your Atlassian account email> and token=<Atlassian API token>.",
    missing=["OAuth sign-in window", "transitions", "comments", "attachments", "boards and sprints", "update / delete issues"],
    actions={
        "search": Action("GET", "/search", query=lambda a: {"jql": str(a.get("jql") or "order by updated DESC"), "maxResults": _int(a.get("max_results"), 20, 1, 100)},
                         pick=lambda p: {"issues": [{"key": i.get("key"), "summary": ((i.get("fields") or {}).get("summary") or ""), "status": (((i.get("fields") or {}).get("status") or {}).get("name") or ""), "assignee": ((((i.get("fields") or {}).get("assignee") or {}).get("displayName") or ""))} for i in ((p or {}).get("issues") or []) if isinstance(i, dict)]}),
        "create_issue": Action("POST", "/issue", needs=("project_key", "summary"),
                               body=lambda a: {"fields": {**{"project": {"key": str(a.get("project_key"))}, "summary": str(a.get("summary")), "issuetype": {"name": str(a.get("issue_type") or "Task")}}, **({"description": _jira_adf(str(a["description"]))} if a.get("description") else {})}},
                               pick=lambda p: {"key": (p or {}).get("key"), "id": (p or {}).get("id"), "url": ((p or {}).get("self") or "")}),
        "get_issue": Action("GET", "/issue/{key}", needs=("key",), pick=lambda p: {"key": (p or {}).get("key"), "summary": (((p or {}).get("fields") or {}).get("summary") or ""), "status": ((((p or {}).get("fields") or {}).get("status") or {}).get("name") or "")}),
    },
    verifies={
        "create_issue": _readback("/issue/{key}", lambda p, a, e: (p or {}).get("key") == e.get("key") and ((p or {}).get("fields") or {}).get("summary") == a.get("summary"), query=lambda a: {"fields": "summary,status"}),
    },
)


GITHUB = ServiceSpec(
    id="github", name="GitHub", feature="G3", creds=("token",), base="https://api.github.com",
    headers=lambda c: {"Authorization": f"Bearer {c.get('token', '')}", "X-GitHub-Api-Version": "2022-11-28"},
    identity=Action("GET", "/user", pick=lambda p: {"login": (p or {}).get("login", ""), "name": (p or {}).get("name") or ""}),
    account=lambda r: str(r.get("login") or r.get("name") or ""),
    auth_help="Paste a GitHub fine-grained or classic personal access token with repo (issues) scope.",
    missing=["OAuth sign-in window", "pull requests", "comments", "merge and delete", "workflows", "projects"],
    actions={
        "list_repos": Action("GET", "/user/repos", query=lambda a: {"sort": "updated", "per_page": _int(a.get("limit"), 20, 1, 100)}, pick=lambda p: {"repos": [{"full_name": r.get("full_name"), "private": r.get("private"), "url": r.get("html_url")} for r in (p if isinstance(p, list) else []) if isinstance(r, dict)]}),
        "list_issues": Action("GET", "/repos/{repo|path}/issues", needs=("repo",), query=lambda a: {"state": str(a.get("state") or "open"), "per_page": _int(a.get("limit"), 20, 1, 100)},
                              pick=lambda p: {"issues": [{"number": i.get("number"), "title": i.get("title", ""), "state": i.get("state", ""), "url": i.get("html_url", ""), "is_pull_request": "pull_request" in i} for i in (p if isinstance(p, list) else []) if isinstance(i, dict)]}),
        "create_issue": Action("POST", "/repos/{repo|path}/issues", needs=("repo", "title"), body=lambda a: {k: v for k, v in {"title": str(a.get("title")), "body": a.get("body"), "labels": a.get("labels") if isinstance(a.get("labels"), list) else None}.items() if v is not None},
                               pick=lambda p: {"number": (p or {}).get("number"), "title": (p or {}).get("title", ""), "url": (p or {}).get("html_url", ""), "state": (p or {}).get("state", "")}),
        "get_issue": Action("GET", "/repos/{repo|path}/issues/{number}", needs=("repo", "number"), pick=lambda p: {"number": (p or {}).get("number"), "title": (p or {}).get("title", ""), "state": (p or {}).get("state", ""), "body": (p or {}).get("body") or ""}),
    },
    verifies={
        "create_issue": _readback("/repos/{repo|path}/issues/{number}", lambda p, a, e: (p or {}).get("number") == e.get("number") and (p or {}).get("title") == a.get("title")),
    },
)


# =====================================================================
# G4: WhatsApp Business Cloud API (official Business Platform adapter)
# =====================================================================

def _wa_pick(payload: Any) -> dict[str, Any]:
    messages = (payload or {}).get("messages") or []
    first = messages[0] if messages and isinstance(messages[0], dict) else {}
    return {"message_id": first.get("id"), "accepted": True}


WHATSAPP_BUSINESS = ServiceSpec(
    id="whatsapp_business", name="WhatsApp Business (Cloud API)", feature="G4", creds=("token", "phone_number_id"), base="https://graph.facebook.com/v21.0",
    identity=Action("GET", "/{phone_number_id}", query=lambda a: {"fields": "display_phone_number,verified_name,quality_rating"}, pick=lambda p: {"name": (p or {}).get("verified_name", ""), "phone": (p or {}).get("display_phone_number", "")}),
    account=lambda r: str(r.get("phone") or r.get("name") or ""),
    auth_help="Enter token=<WhatsApp system user access token with whatsapp_business_messaging> and phone_number_id=<the Cloud API phone number id>.",
    missing=["webhook server for inbound messages", "media upload and download", "template management", "message status webhooks", "pricing and limits UI"],
    actions={
        "send_message": Action("POST", "/{phone_number_id}/messages", needs=("to", "text"),
                               body=lambda a: {"messaging_product": "whatsapp", "recipient_type": "individual", "to": _wa_number(a.get("to")), "type": "text", "text": {"preview_url": False, "body": str(a.get("text"))[:4096]}},
                               pick=_wa_pick),
        "send_template": Action("POST", "/{phone_number_id}/messages", needs=("to", "template_name"),
                                body=lambda a: {"messaging_product": "whatsapp", "to": _wa_number(a.get("to")), "type": "template", "template": {"name": str(a.get("template_name")), "language": {"code": str(a.get("language") or "en_US")}}},
                                pick=_wa_pick),
        "send_media": Action("POST", "/{phone_number_id}/messages", needs=("to", "media_type", "link"),
                             body=lambda a: {"messaging_product": "whatsapp", "to": _wa_number(a.get("to")), "type": str(a.get("media_type")), str(a.get("media_type")): {k: v for k, v in {"link": str(a.get("link")), "caption": a.get("caption"), "filename": a.get("filename")}.items() if v is not None}},
                             pick=_wa_pick),
    },
    unverifiable={
        "send_message": "The WhatsApp Cloud API accepted the request and returned a message id, but it gives no independent read-back. Treat the send as unverified.",
        "send_template": "The WhatsApp Cloud API accepted the template request but gives no independent read-back. Treat the send as unverified.",
        "send_media": "The WhatsApp Cloud API accepted the media request but gives no independent read-back. Treat the send as unverified.",
    },
)


def _wa_number(value: Any) -> str:
    digits = re.sub(r"[^\d]", "", str(value or ""))
    if len(digits) < 7 or len(digits) > 15:
        raise ConnectorError("bad_request", "A WhatsApp number needs digits only, including country code (7 to 15 digits).")
    return digits


# =====================================================================
# Registry table
# =====================================================================

SERVICES: list[ServiceSpec] = [
    # G1
    GMAIL, DRIVE, CALENDAR, GDOCS, GSHEETS, OUTLOOK, ONEDRIVE, DROPBOX,
    # G2
    DISCORD, TEAMS, YOUTUBE, FACEBOOK, LINKEDIN, X,
    # G3
    SHOPIFY, WOOCOMMERCE, STRIPE, PAYPAL, QUICKBOOKS, HUBSPOT, ZOHO, SALESFORCE, ASANA, JIRA, GITHUB,
    # G4
    WHATSAPP_BUSINESS,
]


def build_services(transport: HttpTransport | None = None, features: Callable[[str], bool] | None = None) -> dict[str, RestConnector]:
    return {spec.id: RestConnector(spec, transport=transport, features=features) for spec in SERVICES}
