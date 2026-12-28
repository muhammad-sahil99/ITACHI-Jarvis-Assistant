"""Model providers, model introspection, key pools and quota-aware routing.

All network calls go through HttpTransport so tests can use a fake provider.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import ConfigStore, key_hint, redact
from .quota import QuotaTracker, number
from .quota_manager import QuotaManager

ANTHROPIC_VERSION = "2023-06-01"
SUPPORTED_IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    payload: Any
    text: str
    raw: bytes = b""


@dataclass
class RawBody:
    """A non-JSON request body (multipart upload, form post, binary PUT)."""
    data: bytes
    content_type: str = "application/octet-stream"


class ProviderError(Exception):
    def __init__(self, code: str, message: str, status: int = 0, headers: dict[str, str] | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.headers = headers or {}
        self.retry_after = retry_after


class HttpTransport:
    def request(self, method: str, url: str, headers: dict[str, str] | None = None, json_body: Any = None, timeout: float = 60.0) -> HttpResponse:
        raise NotImplementedError


class UrllibTransport(HttpTransport):
    def request(self, method: str, url: str, headers: dict[str, str] | None = None, json_body: Any = None, timeout: float = 60.0) -> HttpResponse:
        data = None
        hdrs = {"Accept": "application/json", "User-Agent": "Jarvis-Desktop/0.1"}
        hdrs.update(headers or {})
        if isinstance(json_body, RawBody):
            data = json_body.data
            hdrs.setdefault("Content-Type", json_body.content_type)
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = int(resp.status)
                h = {k: v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp else b""
            status = int(exc.code)
            h = {k: v for k, v in (exc.headers.items() if exc.headers else [])}
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise ProviderError("network", f"Could not reach the provider: {type(exc).__name__}") from exc
        text = raw.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text) if text.strip() else None
        except ValueError:
            payload = None
        return HttpResponse(status, h, payload, text, raw)


def _clean_error_message(payload: Any, text: str, keys: list[str]) -> str:
    message = ""
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or err.get("type") or "")
        elif isinstance(err, str):
            message = err
        elif payload.get("message"):
            message = str(payload["message"])
    if not message:
        message = (text or "").strip()[:240] or "Provider returned an error."
    for key in keys:
        if key:
            message = message.replace(key, "***")
    return " ".join(message.split())[:300]


def _retry_after(headers: dict[str, str]) -> float | None:
    low = {str(k).lower(): v for k, v in headers.items()}
    value = number(low.get("retry-after") or low.get("x-ratelimit-reset-requests") or low.get("x-ratelimit-reset-tokens"))
    return value


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    chars = sum(len(str(m.get("content", ""))) for m in messages)
    images = sum(len(m.get("images") or []) for m in messages if isinstance(m.get("images"), list))
    return max(1, chars // 4 + images * 1500)


def validate_message_images(messages: list[dict[str, Any]]) -> None:
    """A2: check user images before any provider call. Up to 4 images per message."""
    for m in messages:
        images = m.get("images")
        if images is None:
            continue
        if not isinstance(images, list) or len(images) > 4:
            raise ProviderError("bad_request", "A message can carry up to 4 images.")
        for img in images:
            if not isinstance(img, dict):
                raise ProviderError("bad_request", "Each image needs mime and data.")
            mime = str(img.get("mime") or "").strip().lower()
            data = img.get("data")
            if mime not in SUPPORTED_IMAGE_MIMES:
                raise ProviderError("bad_request", "Images must be PNG, JPEG, WebP or GIF.")
            if not isinstance(data, str) or not data or len(data) > 12_000_000 or any(not (ch.isalnum() or ch in "+/=\r\n") for ch in data):
                raise ProviderError("bad_request", "The image data is not valid base64.")


def _vision_heuristic(model: str) -> bool:
    m = model.lower()
    terms = ("vision", "gemini", "gpt-4o", "gpt-4.1", "gpt-5", "claude-3", "claude-4", "claude-sonnet-4", "claude-opus-4", "claude-haiku-4", "vl", "-omni", "pixtral", "llava", "qwen2.5-vl", "qwen3-vl")
    return any(t in m for t in terms)


def _context_heuristic(model: str) -> int:
    m = model.lower()
    if any(t in m for t in ("128k", "sonnet-4", "gpt-4.1", "gpt-4o", "gemini-2.5", "gemini-3")):
        return 128_000
    if any(t in m for t in ("32k", "haiku", "mini")):
        return 32_000
    if "claude" in m:
        return 200_000
    return 32_000


class KeyPool:
    """Least-recently-used key choice. Health and order live in the quota ledger."""

    def __init__(self, tracker: QuotaTracker):
        self.tracker = tracker

    def candidates(self, provider: dict[str, Any], model: str, est_tokens: int, now: float | None = None) -> list[dict[str, Any]]:
        keys = provider.get("keys") or []
        if not keys:
            if provider.get("requires_key", True):
                return []
            keys = [{"id": "__none__", "value": "", "label": "local"}]
        if not self.tracker.model_available(provider["id"], model):
            return []
        out = []
        for key in keys:
            kid = str(key.get("id", "__none__"))
            if not self.tracker.is_available(provider, kid, model, now, est_tokens):
                continue
            h = self.tracker.ledger.health.get(self.tracker.hkey(provider["id"], kid))
            out.append({"key": key, "last_used": h.last_used if h else 0.0, "score": self.tracker.remaining_score(provider, kid, model)})
        out.sort(key=lambda k: (-k["score"], k["last_used"]))
        return out


class ProviderService:
    def __init__(self, store: ConfigStore, transport: HttpTransport | None = None, tracker: QuotaTracker | None = None, clock: Callable[[], float] = time.time,
                 emit: Callable[[str, dict[str, Any]], None] | None = None, features: Callable[[str], bool] | None = None):
        self.store = store
        self.transport = transport or UrllibTransport()
        self.tracker = tracker or QuotaTracker(store.home / "quota_state.json", clock=clock)
        self.clock = clock
        self.emit = emit or (lambda _name, _data: None)
        self.features = features or (lambda _fid: True)
        self.config = self.store.load()
        self.keys = KeyPool(self.tracker)
        # D3: the dedicated quota manager runs the attempt ladder.
        self.manager = QuotaManager(self.tracker, clock=clock, emit=self.emit, features=self.features)

    # ---------- configuration ----------
    def reload(self) -> dict[str, Any]:
        self.config = self.store.load()
        return self.config

    def _provider(self, provider_id: str) -> dict[str, Any]:
        pid = provider_id.strip().lower()
        for p in self.config["providers"]:
            if p["id"] == pid:
                return p
        raise ProviderError("unknown_provider", f"Unknown provider: {provider_id}")

    def list_redacted(self) -> dict[str, Any]:
        return redact(self.config)

    def configure(self, provider_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        pid = provider_id.strip().lower()
        if not pid:
            raise ProviderError("bad_request", "Provider id is required.")
        existing = next((p for p in self.config["providers"] if p["id"] == pid), None)
        if existing is None:
            if not patch.get("type"):
                raise ProviderError("unknown_provider", f"Unknown provider: {provider_id}")
            p = {"id": pid, "label": patch.get("label") or pid, "type": "openai_compatible", "base_url": "", "models": [], "enabled": True, "priority": 50, "managed_quotas": False, "requires_key": True, "keys": [], "model_info": {}, "extra": {}, "models_path": "/models"}
            self.config["providers"].append(p)
            existing = p
        allowed = {"label", "type", "base_url", "models_path", "models", "enabled", "priority", "managed_quotas", "requires_key", "limits", "model_info", "extra"}
        for name in allowed:
            if name not in patch:
                continue
            value = patch[name]
            if name == "base_url":
                value = str(value or "").strip().rstrip("/")
                if value and not (value.startswith("https://") or value.startswith("http://127.0.0.1") or value.startswith("http://localhost")):
                    raise ProviderError("bad_request", "Base URL must use https, or http on localhost.")
            if name == "models_path":
                value = "/" + str(value or "/models").strip().lstrip("/")
            if name == "models":
                seen: set[str] = set()
                value = [str(m).strip() for m in (value or []) if str(m).strip() and not (str(m).strip() in seen or seen.add(str(m).strip()))]
            if name in ("priority", "enabled", "managed_quotas", "requires_key"):
                if name == "priority":
                    value = max(0, min(1000, int(value)))
                else:
                    value = bool(value)
            existing[name] = value
        existing["type"] = str(existing.get("type") or "openai_compatible").strip().lower()
        if existing["type"] not in ("openai_compatible", "gemini", "anthropic"):
            raise ProviderError("bad_request", "Provider type must be openai_compatible, gemini or anthropic.")
        self.config = self.store.save(self.config)
        return redact(self.config)

    def add_key(self, provider_id: str, value: str, label: str = "") -> dict[str, Any]:
        p = self._provider(provider_id)
        value = (value or "").strip()
        if len(value) < 4 or any(ch.isspace() for ch in value):
            raise ProviderError("bad_request", "Enter a valid key without spaces.")
        duplicate = next((k for k in p["keys"] if k.get("value") == value), None)
        if duplicate is None:
            p["keys"].append({"id": uuid.uuid4().hex[:8], "value": value, "label": (label or "").strip()[:60]})
            self.config = self.store.save(self.config)
            self.emit("providers.keys", {"provider_id": p["id"], "count": len(p["keys"])})
        return redact(self.config)

    def set_key_limits(self, provider_id: str, key_id: str, limits: dict[str, Any] | None) -> dict[str, Any]:
        """D2: per-key manual limits. Empty limits remove them; managed quotas ignore limits at run time."""
        p = self._provider(provider_id)
        key = next((k for k in p.get("keys") or [] if str(k.get("id")) == str(key_id)), None)
        if key is None:
            raise ProviderError("unknown_key", f"No key '{key_id}' for provider {p['id']}.")
        if limits is None or limits == {}:
            key.pop("limits", None)
        else:
            if not isinstance(limits, dict):
                raise ProviderError("bad_request", "limits must be an object with rpm, rpd, tpm, requests or tokens.")
            allowed = {"rpm", "rpd", "tpm", "requests", "tokens"}
            unknown = [str(k) for k in limits if k not in allowed]
            if unknown:
                raise ProviderError("bad_request", "Unknown limit name(s): " + ", ".join(unknown) + ". Use rpm, rpd, tpm, requests or tokens.")
            clean: dict[str, int] = {}
            for name in ("rpm", "rpd", "tpm", "requests", "tokens"):
                if limits.get(name) is None:
                    continue
                try:
                    value = int(limits[name])
                except (TypeError, ValueError) as exc:
                    raise ProviderError("bad_request", f"{name} must be a whole number.") from exc
                if value < 0 or value > 100_000_000:
                    raise ProviderError("bad_request", f"{name} is out of range.")
                clean[name] = value
            if clean:
                key["limits"] = clean
            else:
                key.pop("limits", None)
        self.config = self.store.save(self.config)
        self.emit("providers.keys", {"provider_id": p["id"], "count": len(p["keys"])})
        return redact(self.config)

    def set_routing(self, patch: dict[str, Any]) -> dict[str, Any]:
        """D4: user routing settings: per-purpose/role model preferences and difficulty routing."""
        if not isinstance(patch, dict):
            raise ProviderError("bad_request", "routing must be an object.")
        routing = self.config.setdefault("routing", {})
        allowed = {"allow_paid", "max_attempts", "default_purpose", "model_preferences", "difficulty"}
        for name, value in patch.items():
            if name not in allowed:
                raise ProviderError("bad_request", f"Unknown routing setting: {name}")
            if name == "allow_paid":
                routing[name] = bool(value)
            elif name == "max_attempts":
                try:
                    routing[name] = max(1, min(12, int(value)))
                except (TypeError, ValueError) as exc:
                    raise ProviderError("bad_request", "max_attempts must be a whole number.") from exc
            elif name == "default_purpose":
                routing[name] = str(value or "chef").strip().lower()[:40] or "chef"
            elif name == "model_preferences":
                if not isinstance(value, dict):
                    raise ProviderError("bad_request", "model_preferences must be an object: purpose or role -> model name.")
                prefs: dict[str, str] = {}
                for purpose, model in value.items():
                    key_name = str(purpose or "").strip().lower()[:40]
                    if not key_name or model in (None, ""):
                        continue
                    prefs[key_name] = str(model).strip()[:120]
                routing[name] = prefs
            elif name == "difficulty":
                if not isinstance(value, dict):
                    raise ProviderError("bad_request", "difficulty must be an object.")
                cfg = dict(routing.get("difficulty") or {})
                if "enabled" in value:
                    cfg["enabled"] = bool(value["enabled"])
                for num in ("easy_max_tokens", "easy_max_chars"):
                    if num in value:
                        try:
                            cfg[num] = max(20, int(value[num]))
                        except (TypeError, ValueError) as exc:
                            raise ProviderError("bad_request", f"{num} must be a whole number.") from exc
                if "hard_keywords" in value:
                    if not isinstance(value["hard_keywords"], list):
                        raise ProviderError("bad_request", "hard_keywords must be a list of words.")
                    cfg["hard_keywords"] = [str(w)[:40] for w in value["hard_keywords"] if str(w).strip()][:60]
                routing[name] = cfg
        self.config = self.store.save(self.config)
        return redact(self.config)

    def remove_key(self, provider_id: str, key_id: str) -> dict[str, Any]:
        p = self._provider(provider_id)
        removed = [k for k in p["keys"] if k.get("id") == key_id]
        p["keys"] = [k for k in p["keys"] if k.get("id") != key_id]
        self.config = self.store.save(self.config)
        delete_secret = getattr(self.store, "delete_key_secret", None)
        if callable(delete_secret):
            for k in removed:
                delete_secret(p["id"], str(k.get("id") or ""))
        return redact(self.config)

    # ---------- model discovery ----------
    def _require_key(self, p: dict[str, Any]) -> dict[str, Any]:
        if p.get("keys"):
            return p["keys"][0]
        if p.get("requires_key", True):
            raise ProviderError("no_key", f"Add a key for {p.get('label') or p['id']} first.")
        return {"id": "__none__", "value": ""}

    def _discover_request(self, p: dict[str, Any], key: dict[str, Any]) -> tuple[str, dict[str, str]]:
        base = str(p.get("base_url") or "").rstrip("/")
        if not base:
            raise ProviderError("no_base_url", "Set the provider base URL first.")
        typ = p.get("type", "openai_compatible")
        if typ == "anthropic":
            return base + "/models?limit=100", {"x-api-key": key["value"], "anthropic-version": ANTHROPIC_VERSION}
        if typ == "gemini":
            sep = "&" if "?" in base else "?"
            return f"{base}/models{sep}key={urllib.parse.quote(key['value'])}{sep}pageSize=200", {}
        path = "/" + str(p.get("models_path") or "/models").lstrip("/")
        headers = {"Authorization": f"Bearer {key['value']}"} if key["value"] else {}
        return base + path, headers

    @staticmethod
    def _parse_models(payload: Any, typ: str) -> list[str]:
        items: list[Any] = []
        if isinstance(payload, dict):
            for field_name in ("data", "models", "items"):
                if isinstance(payload.get(field_name), list):
                    items = payload[field_name]
                    break
        elif isinstance(payload, list):
            items = payload
        found: list[str] = []
        for item in items:
            if isinstance(item, str):
                name = item
            elif isinstance(item, dict):
                methods = item.get("supportedGenerationMethods") or item.get("supported_generation_methods")
                if typ == "gemini" and isinstance(methods, list) and methods and "generateContent" not in methods:
                    continue
                name = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
            else:
                continue
            if name.startswith("models/"):
                name = name[len("models/"):]
            if name and name not in found:
                found.append(name)
        return sorted(found)[:2000]

    def introspect(self, provider_id: str) -> dict[str, Any]:
        p = self._provider(provider_id)
        key = self._require_key(p)
        url, headers = self._discover_request(p, key)
        try:
            resp = self.transport.request("GET", url, headers=headers, timeout=30)
        except ProviderError as exc:
            raise ProviderError(exc.code, _clean_error_message(None, exc.message, [key["value"]])) from exc
        if not (200 <= resp.status < 300):
            kind = "auth" if resp.status in (401, 403) else "rate_limit" if resp.status == 429 else "http"
            raise ProviderError(kind, _clean_error_message(resp.payload, resp.text, [key["value"]]), resp.status, resp.headers, _retry_after(resp.headers))
        models = self._parse_models(resp.payload, p.get("type", "openai_compatible"))
        if not models:
            raise ProviderError("empty_model_list", "The endpoint returned no models. Check the URL and model-list path.")
        p["models"] = models
        self.config = self.store.save(self.config)
        self.emit("providers.models", {"provider_id": p["id"], "count": len(models)})
        return redact(self.config)

    # ---------- routing ----------
    def model_info(self, p: dict[str, Any], model: str) -> dict[str, Any]:
        raw = (p.get("model_info") or {}).get(model) or {}
        return {
            "vision": bool(raw.get("vision", _vision_heuristic(model))),
            "context": int(raw.get("context", _context_heuristic(model))),
            "tools": bool(raw.get("tools", True)),
            "input_per_million": float(raw.get("input_per_million", 0.0) or 0.0),
            "output_per_million": float(raw.get("output_per_million", 0.0) or 0.0),
        }

    HARD_WORDS = (
        "step by step", "plan", "analy", "debug", "architecture", "refactor", "design", "compare", "research", "investigate",
        "implement", "why ", "explain in detail", "prove", "optimi", "strategy", "write code", "build a", "trade-off", "migrate",
    )

    def difficulty(self, params: dict[str, Any]) -> str:
        """D4: easy or hard for this request. An explicit hint wins; otherwise a simple text heuristic."""
        asked = str(params.get("difficulty") or "").strip().lower()
        if asked in ("easy", "hard"):
            return asked
        routing = self.config.get("routing") or {}
        cfg = routing.get("difficulty") or {}
        if cfg.get("enabled") is False:
            return ""
        if (params.get("needs") or {}).get("vision"):
            return "hard"
        easy_tokens = int(cfg.get("easy_max_tokens", 350))
        easy_chars = int(cfg.get("easy_max_chars", 1200))
        keywords = cfg.get("hard_keywords") or self.HARD_WORDS
        chars = 0
        user_turns = 0
        user_texts: list[str] = []
        for m in params.get("messages") or []:
            if not isinstance(m, dict) or m.get("role") == "system":
                continue  # the tool guide is long for every turn and says nothing about difficulty
            content = m.get("content")
            text = content if isinstance(content, str) else str(content or "")
            chars += len(text)
            if m.get("role") == "user":
                user_turns += 1
                user_texts.append(text)
        user_text = " ".join(user_texts).lower()
        if any(str(word).lower() in user_text for word in keywords):
            return "hard"
        if chars // 4 > easy_tokens or user_turns > 4 or len(user_text) > easy_chars:
            return "hard"
        return "easy"

    def candidates(self, params: dict[str, Any], difficulty: str | None = None) -> list[dict[str, Any]]:
        needs = params.get("needs") or {}
        purpose = str(params.get("purpose") or "chef").strip().lower()
        routing = self.config.get("routing") or {}
        wanted_model = params.get("model")
        wanted_provider = str(params.get("provider_id") or "").strip().lower()
        if difficulty is None:
            difficulty = self.difficulty(params) if self.features("D4") else ""
        prefs = routing.get("model_preferences") or {}
        preferred = prefs.get(purpose)
        class_preferred = prefs.get(difficulty) if difficulty else None
        prompt_tokens = _estimate_tokens(params.get("messages") or [])
        max_tokens = int(params.get("max_tokens") or 1024)
        allow_paid = routing.get("allow_paid", True)
        now = self.clock()
        out: list[dict[str, Any]] = []
        for p in self.config["providers"]:
            if not p.get("enabled", True):
                continue
            if wanted_provider and p["id"] != wanted_provider:
                continue
            if not allow_paid and not (p.get("managed_quotas") or p["id"] == "ollama"):
                continue
            models = list(p.get("models") or [])
            if wanted_model:
                models = [m for m in models if m == wanted_model]
            for model in models:
                if needs.get("vision") and not self.model_info(p, model)["vision"]:
                    continue
                if needs.get("min_context") and self.model_info(p, model)["context"] < int(needs["min_context"]):
                    continue
                if needs.get("tools") and not self.model_info(p, model)["tools"]:
                    continue
                for key_c in self.keys.candidates(p, model, prompt_tokens + max_tokens, now):
                    latency = self.tracker.ledger.latency.get(f"{p['id']}\x1f{model}", 2.0)
                    bonus = 0
                    if wanted_model:
                        bonus += 1000
                    if wanted_provider:
                        bonus += 500
                    if preferred and model == preferred:
                        bonus += 300
                    if class_preferred and model == class_preferred:
                        bonus += 200
                    # Managed provider goes first, then user priority. Quota health
                    # and latency break ties, so exhausted models move aside.
                    out.append({
                        "provider": p,
                        "model": model,
                        "key": key_c["key"],
                        "score": (bonus + int(p.get("priority", 50)), round(key_c["score"] * 10, 3), -round(latency, 3), -key_c["last_used"]),
                    })
        out.sort(key=lambda c: c["score"], reverse=True)
        return out

    # ---------- model calls ----------
    def chat(self, params: dict[str, Any]) -> dict[str, Any]:
        messages = params.get("messages")
        if not isinstance(messages, list) or not messages or any(not isinstance(m, dict) or "role" not in m for m in messages):
            raise ProviderError("bad_request", "messages must be a non-empty list of role/content objects.")
        validate_message_images(messages)
        if any(m.get("images") for m in messages):
            # A message with an image always needs a vision-capable model.
            params = dict(params)
            needs = dict(params.get("needs") or {})
            needs["vision"] = True
            params["needs"] = needs
        difficulty = self.difficulty(params) if self.features("D4") else ""
        candidates = self.candidates(params, difficulty=difficulty)
        if not candidates:
            ready = [p for p in self.config["providers"] if p.get("enabled") and (p.get("keys") or not p.get("requires_key", True)) and p.get("models")]
            if not ready:
                raise ProviderError("no_provider", "No model provider is ready. Open Models and add a provider key or freellmapi URL.")
            raise ProviderError("no_route", "No provider with quota and the needed model capability is available. Check Models and Usage, or wait for a quota reset.")
        response = self.manager.run(self, params, candidates)
        response["difficulty"] = difficulty
        return response

    def _cooldown_for(self, exc: ProviderError, p: dict[str, Any], key_id: str | None = None) -> float:
        return self.manager.cooldown_for(exc, p, key_id)

    def _request(self, p: dict[str, Any], key: dict[str, Any], method: str, url: str, headers: dict[str, str], body: Any, timeout: float, model: str = "") -> HttpResponse:
        try:
            resp = self.transport.request(method, url, headers=headers, json_body=body, timeout=timeout)
        except ProviderError as exc:
            raise ProviderError(exc.code, _clean_error_message(None, exc.message, [key.get("value", "")])) from exc
        if 200 <= resp.status < 300:
            self.tracker.note_headers(p, str(key.get("id", "__none__")), model, resp.headers)
            return resp
        msg = _clean_error_message(resp.payload, resp.text, [key.get("value", "")])
        if resp.status == 429:
            raise ProviderError("rate_limit", msg or "Provider rate limit reached.", resp.status, resp.headers, _retry_after(resp.headers))
        if resp.status == 402:
            raise ProviderError("quota", msg or "Provider quota is exhausted.", resp.status, resp.headers, _retry_after(resp.headers))
        if resp.status in (401, 403):
            raise ProviderError("auth", msg or "The provider rejected the key.", resp.status, resp.headers)
        if resp.status == 404:
            raise ProviderError("model_unavailable", msg or "The model or endpoint was not found.", resp.status, resp.headers)
        if resp.status >= 500:
            raise ProviderError("server", msg or "The provider had a server error.", resp.status, resp.headers, _retry_after(resp.headers))
        raise ProviderError("bad_request", msg or "The provider rejected the request.", resp.status, resp.headers)

    def _call(self, p: dict[str, Any], key: dict[str, Any], model: str, messages: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
        typ = p.get("type", "openai_compatible")
        timeout = float(params.get("timeout") or 60)
        max_tokens = int(params.get("max_tokens") or 1024)
        temperature = params.get("temperature")
        base = str(p.get("base_url") or "").rstrip("/")
        if not base:
            raise ProviderError("bad_request", "The provider has no base URL.")
        try:
            if typ == "anthropic":
                url = base + "/messages"
                headers = {"x-api-key": key["value"], "anthropic-version": ANTHROPIC_VERSION}
                system = "\n\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
                turns: list[dict[str, Any]] = []
                for m in messages:
                    role = "assistant" if m.get("role") == "assistant" else "user"
                    text = str(m.get("content", ""))
                    images = m.get("images") or []
                    if images:
                        blocks: list[dict[str, Any]] = []
                        if text:
                            blocks.append({"type": "text", "text": text})
                        for img in images:
                            blocks.append({"type": "image", "source": {"type": "base64", "media_type": img["mime"], "data": img["data"]}})
                        content: Any = blocks
                    else:
                        content = text
                    if turns and turns[-1]["role"] == role:
                        prev = turns[-1]["content"]
                        if isinstance(prev, str) and isinstance(content, str):
                            turns[-1]["content"] = prev + "\n\n" + content
                        else:
                            prev_blocks = prev if isinstance(prev, list) else ([{"type": "text", "text": prev}] if prev else [])
                            cur_blocks = content if isinstance(content, list) else ([{"type": "text", "text": content}] if content else [])
                            turns[-1]["content"] = prev_blocks + cur_blocks
                    else:
                        turns.append({"role": role, "content": content})
                if not turns or turns[0]["role"] != "user":
                    turns.insert(0, {"role": "user", "content": "(continue)"})
                body: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": turns}
                if system:
                    body["system"] = system
                if temperature is not None and (p.get("extra") or {}).get("supports_temperature", True):
                    body["temperature"] = float(temperature)
                resp = self._request(p, key, "POST", url, headers, body, timeout, model)
                data = resp.payload or {}
                content = "\n".join(str(part.get("text", "")) for part in data.get("content", []) if isinstance(part, dict) and part.get("type") == "text")
                usage = data.get("usage") or {}
                return {"content": content, "usage": {"input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0)}}
            if typ == "gemini":
                url = f"{base}/models/{urllib.parse.quote(model, safe='-._~')}:generateContent?key={urllib.parse.quote(key['value'])}"
                contents: list[dict[str, Any]] = []
                system_parts: list[str] = []
                for m in messages:
                    if m.get("role") == "system":
                        system_parts.append(str(m.get("content", "")))
                        continue
                    role = "model" if m.get("role") == "assistant" else "user"
                    text = str(m.get("content", ""))
                    new_parts: list[dict[str, Any]] = []
                    if text or not m.get("images"):
                        new_parts.append({"text": text})
                    for img in m.get("images") or []:
                        new_parts.append({"inline_data": {"mime_type": img["mime"], "data": img["data"]}})
                    if contents and contents[-1]["role"] == role:
                        contents[-1]["parts"].extend(new_parts)
                    else:
                        contents.append({"role": role, "parts": new_parts})
                if not contents or contents[0]["role"] != "user":
                    contents.insert(0, {"role": "user", "parts": [{"text": "(continue)"}]})
                generation: dict[str, Any] = {"maxOutputTokens": max_tokens}
                if temperature is not None:
                    generation["temperature"] = float(temperature)
                body = {"contents": contents, "generationConfig": generation}
                if system_parts:
                    body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
                resp = self._request(p, key, "POST", url, {}, body, timeout, model)
                data = resp.payload or {}
                candidates = data.get("candidates") or []
                parts = (((candidates[0] if candidates else {}).get("content") or {}).get("parts") or [])
                content = "\n".join(str(part.get("text", "")) for part in parts if isinstance(part, dict) and "text" in part)
                usage = data.get("usageMetadata") or {}
                return {"content": content, "usage": {"input_tokens": usage.get("promptTokenCount", 0), "output_tokens": usage.get("candidatesTokenCount", 0)}}
            # OpenAI-compatible (OpenAI, freellmapi, OpenRouter, Groq, Ollama, ...)
            url = base + "/chat/completions"
            headers = {"Authorization": f"Bearer {key['value']}"} if key["value"] else {}
            wire_messages: list[dict[str, Any]] = []
            for m in messages:
                images = m.get("images") or []
                if images:
                    parts: list[dict[str, Any]] = []
                    text = str(m.get("content", ""))
                    if text:
                        parts.append({"type": "text", "text": text})
                    for img in images:
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{img['mime']};base64,{img['data']}"}})
                    wire_messages.append({"role": m.get("role", "user"), "content": parts})
                else:
                    wire_messages.append({k: m.get(k) for k in ("role", "content") if k in m})
            body = {"model": model, "messages": wire_messages}
            field_name = str((p.get("extra") or {}).get("max_tokens_field", "max_tokens"))
            if field_name.lower() != "none":
                body[field_name] = max_tokens
            if temperature is not None and (p.get("extra") or {}).get("supports_temperature", True):
                body["temperature"] = float(temperature)
            resp = self._request(p, key, "POST", url, headers, body, timeout, model)
            data = resp.payload or {}
            choices = data.get("choices") or []
            message = (choices[0] if choices else {}).get("message") or {}
            content = message.get("content")
            if isinstance(content, list):
                content = "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            usage = data.get("usage") or {}
            return {"content": str(content or ""), "usage": {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)}}
        except ValueError as exc:
            raise ProviderError("bad_response", "The provider returned a malformed response.") from exc

    def quota(self) -> list[dict[str, Any]]:
        return self.tracker.snapshot(self.config)
