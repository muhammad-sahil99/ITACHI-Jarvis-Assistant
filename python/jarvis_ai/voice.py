"""Natural speech hooks. No robotic SAPI fallback anywhere in Jarvis.

The text-to-speech path uses a neural provider voice (OpenAI's speech model by
default). Two-way realtime conversation and WhatsApp call audio need more than
HTTP speech calls; those parts are scaffolded here and are not claimed as live.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable

from .providers import HttpTransport, ProviderError, UrllibTransport

DEFAULT_VOICE = "marin"
DEFAULT_MODEL = "gpt-4o-mini-tts"
SPEECH_URL = "https://api.openai.com/v1/audio/speech"
FAILOVER_STATUSES = (401, 403, 429, 500, 502, 503, 504)


class VoiceError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class VoiceService:
    """Neural text-to-speech through the user's OpenAI key. No key means no voice.

    D3: when several OpenAI keys exist and the first one is refused or rate
    limited, the next key is tried. The provider is still OpenAI; no robotic
    Windows voice is ever used.
    """

    def __init__(self, key_getter: Callable[[], str | None], home: Path | str, transport: HttpTransport | None = None,
                 voice: str = DEFAULT_VOICE, model: str = DEFAULT_MODEL, keys_getter: Callable[[], list[str]] | None = None,
                 features: Callable[[str], bool] | None = None):
        self._key_getter = key_getter
        self._keys_getter = keys_getter
        self._features = features or (lambda _fid: True)
        self.home = Path(home)
        self.transport = transport or UrllibTransport()
        self.voice = voice
        self.model = model
        self._call_audio_ready = False  # set only by a working CallAudioRoute in the worker session

    def _keys(self) -> list[str]:
        keys: list[str] = []
        if self._keys_getter is not None:
            try:
                keys = [str(k) for k in (self._keys_getter() or []) if str(k or "").strip()]
            except Exception:
                keys = []
        if not keys:
            key = self._key_getter()
            if key:
                keys = [str(key)]
        return keys

    def available(self) -> bool:
        return bool(self._keys())

    def call_audio_ready(self) -> bool:
        return bool(self._call_audio_ready and self.available())

    def status(self) -> dict[str, Any]:
        return {
            "available": self.available(), "natural_voice": True, "voice": self.voice, "model": self.model,
            "call_audio_ready": self.call_audio_ready(),
            "note": "Neural TTS is configured when available. The two-way call audio route is a separate Windows worker-session component and is not built yet.",
        }

    def speak(self, text: str, out_path: Path | str | None = None) -> dict[str, Any]:
        text = str(text or "").strip()
        if not text:
            raise VoiceError("bad_request", "There is no text to speak.")
        keys = self._keys()
        if not keys:
            raise VoiceError("no_voice_provider", "Natural voice needs an OpenAI key in Models. Jarvis will not fall back to a robotic Windows voice.")
        target = Path(out_path) if out_path else self.home / "voice" / f"speech-{uuid.uuid4().hex[:10]}.mp3"
        target.parent.mkdir(parents=True, exist_ok=True)
        body = {"model": self.model, "voice": self.voice, "input": text[:4096], "format": "mp3"}
        failover = bool(self._features("D3"))
        refused: list[str] = []
        for index, key in enumerate(keys):
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "audio/mpeg", "User-Agent": "Jarvis-Desktop/0.1"}
            try:
                resp = self.transport.request("POST", SPEECH_URL, headers=headers, json_body=body, timeout=60.0)
            except ProviderError as exc:
                if not failover or exc.code != "network" or index + 1 >= len(keys):
                    raise VoiceError("network", "The voice provider could not be reached.") from exc
                refused.append("network")
                continue
            if not (200 <= resp.status < 300):
                if failover and resp.status in FAILOVER_STATUSES and index + 1 < len(keys):
                    refused.append(f"status {resp.status}")
                    continue
                raise VoiceError("voice_failed", f"The voice provider returned status {resp.status}.")
            audio = resp.raw or (resp.text or "").encode("utf-8")
            if not audio:
                raise VoiceError("voice_failed", "The voice provider returned no audio.")
            target.write_bytes(audio)
            return {"ok": True, "path": str(target), "bytes": len(audio), "voice": self.voice, "model": self.model, "natural": True,
                    "key_index": index, "failover": index > 0}
        raise VoiceError("voice_failed", "All voice keys failed (" + ", ".join(refused) + ").")


class CallAudioRoute:
    """Contract for sending Jarvis speech into a call and reading the remote voice.

    A Windows worker-session implementation needs a virtual audio endpoint or a
    tested WebRTC media bridge. This base class refuses to pretend it works.
    """

    name = "unconfigured"

    def available(self) -> bool:
        return False

    def start(self, call_id: str) -> None:
        raise VoiceError("audio_route_unavailable", "No call audio route is installed in the worker session. The call needs manual takeover or the official calling adapter.")

    def stop(self, call_id: str) -> None:
        return None

    def send_agent_audio(self, pcm16: bytes) -> None:
        raise VoiceError("audio_route_unavailable", "No call audio route is installed.")

    def remote_audio(self) -> bytes:
        return b""
