"""D3: the one place that runs the provider attempt ladder.

It orders nothing by itself (candidates arrive scored), but it owns cooldown
decisions, exponential backoff for repeated network/server failures, fallback
across keys and providers, retries with the same messages, and the
providers.fallback / providers.used events.
"""
from __future__ import annotations

import time
from typing import Any, Callable


def _header_number(value: Any) -> float | None:
    if value is None:
        return None
    from .quota import number

    return number(value)


class QuotaManager:
    def __init__(self, tracker: Any, clock: Callable[[], float] = time.time, emit: Callable[[str, dict[str, Any]], None] | None = None,
                 features: Callable[[str], bool] | None = None, perf_counter: Callable[[], float] = time.perf_counter):
        self.tracker = tracker
        self.clock = clock
        self.emit = emit or (lambda _name, _data: None)
        self.features = features or (lambda _fid: True)
        self.perf_counter = perf_counter

    def enabled(self, feature_id: str) -> bool:
        try:
            return bool(self.features(feature_id))
        except Exception:
            return True

    def cooldown_for(self, exc: Any, provider: dict[str, Any], key_id: str | None = None) -> float:
        """Seconds to cool one key after a provider error. D3 turns repeated failures into longer waits."""
        code = getattr(exc, "code", "")
        if code == "rate_limit":
            retry_after = getattr(exc, "retry_after", None)
            if retry_after:
                return max(1.0, min(86400.0, float(retry_after)))
            headers = {str(k).lower(): v for k, v in (getattr(exc, "headers", None) or {}).items()}
            reset = _header_number(headers.get("retry-after") or headers.get("x-ratelimit-reset-requests") or headers.get("x-ratelimit-reset-tokens"))
            return max(1.0, min(86400.0, reset)) if reset else 60.0
        if code == "quota":
            return 3600.0
        if code == "auth":
            return 900.0
        base = 20.0 if code in ("network", "timeout") else 10.0 if code == "server" else 0.0
        if base <= 0:
            return 0.0
        if not self.enabled("D3"):
            return base
        # D3: repeated failures on the same key double the wait, up to 10 minutes.
        streak = 1
        if key_id is not None:
            health = self.tracker.ledger.health.get(self.tracker.hkey(provider["id"], key_id))
            streak = (health.failure_streak if health else 0) + 1
        return min(base * (2 ** min(streak - 1, 5)), 600.0)

    def run(self, service: Any, params: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any]:
        """Try candidates in order with the same messages until one works. Never retries the same key twice."""
        from .providers import ProviderError

        messages = params["messages"]
        routing = service.config.get("routing") or {}
        max_attempts = min(len(candidates), max(1, int(routing.get("max_attempts", 4))))
        last_error: Any = None
        attempts: list[dict[str, Any]] = []
        for cand in candidates[:max_attempts]:
            p: dict[str, Any] = cand["provider"]
            model: str = cand["model"]
            key: dict[str, Any] = cand["key"]
            kid = str(key.get("id", "__none__"))
            self.tracker.begin(p["id"], kid)
            started = self.perf_counter()
            try:
                result = service._call(p, key, model, messages, params)
            except ProviderError as exc:
                last_error = exc
                delay = self.cooldown_for(exc, p, kid)
                if exc.code == "rate_limit":
                    self.tracker.record_failure(p["id"], kid, model, "rate_limit", delay or exc.retry_after or 60)
                elif exc.code in ("quota", "auth", "model_unavailable"):
                    self.tracker.record_failure(p["id"], kid, model, exc.code, delay)
                elif exc.code in ("network", "server", "timeout"):
                    self.tracker.record_failure(p["id"], kid, model, exc.code, delay)
                else:
                    # Bad prompt or unsupported request: another provider will not fix it.
                    self.tracker.record_failure(p["id"], kid, model, exc.code, 0)
                    if exc.code in ("bad_request", "cancelled"):
                        raise
                if exc.code == "model_unavailable":
                    self.tracker.cooldown_model(p["id"], model, 300, "model unavailable")
                attempts.append({"provider_id": p["id"], "model": model, "key_id": kid, "ok": False, "error": exc.code, "status": exc.status})
                self.emit("providers.fallback", {"from": p["id"], "model": model, "code": exc.code, "next": len(attempts) < max_attempts})
                continue
            latency = self.perf_counter() - started
            usage = result.get("usage") or {}
            in_tok = int(usage.get("input_tokens") or 0)
            out_tok = int(usage.get("output_tokens") or 0)
            info = service.model_info(p, model)
            cost = (in_tok * info["input_per_million"] + out_tok * info["output_per_million"]) / 1_000_000.0
            self.tracker.record_success(p["id"], kid, model, in_tok, out_tok, cost, latency)
            attempts.append({"provider_id": p["id"], "model": model, "key_id": kid, "ok": True})
            response = {
                "content": result.get("content", ""),
                "provider_id": p["id"],
                "provider": p.get("label") or p["id"],
                "model": model,
                "key_id": kid,
                "usage": {"input_tokens": in_tok, "output_tokens": out_tok, "cost_usd": round(cost, 8)},
                "latency_ms": round(latency * 1000, 1),
                "attempts": attempts,
            }
            self.emit("providers.used", {"provider_id": p["id"], "model": model, "latency_ms": response["latency_ms"]})
            return response
        if last_error:
            raise ProviderError(last_error.code, last_error.message, last_error.status)
        raise ProviderError("no_route", "All provider attempts failed.")
