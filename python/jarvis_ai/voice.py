"""Natural speech hooks. No robotic SAPI fallback anywhere in Jarvis.

The text-to-speech path uses a neural provider voice (OpenAI's speech model by
default). Two-way realtime conversation and WhatsApp call audio need more than
HTTP speech calls; those parts are scaffolded here and are not claimed as live.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable

from .providers import HttpTransport, ProviderError, RawBody, UrllibTransport

DEFAULT_VOICE = "marin"
DEFAULT_MODEL = "gpt-4o-mini-tts"
DEFAULT_STT_MODEL = "gpt-4o-mini-transcribe"
SPEECH_URL = "https://api.openai.com/v1/audio/speech"
TRANSCRIBE_URL = "https://api.openai.com/v1/audio/transcriptions"
FAILOVER_STATUSES = (401, 403, 429, 500, 502, 503, 504)
MAX_AUDIO_BYTES = 25 * 1024 * 1024
AUDIO_TYPES = {
    ".mp3": "audio/mpeg", ".mpga": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".mp4": "audio/mp4", ".webm": "audio/webm", ".ogg": "audio/ogg", ".flac": "audio/flac",
}
DEFAULT_PREFS = {"auto_speak": True, "voice": DEFAULT_VOICE, "stt_model": DEFAULT_STT_MODEL}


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
                 features: Callable[[str], bool] | None = None, stt_model: str = DEFAULT_STT_MODEL,
                 prefs_path: Path | str | None = None):
        self._key_getter = key_getter
        self._keys_getter = keys_getter
        self._features = features or (lambda _fid: True)
        self.home = Path(home)
        self.transport = transport or UrllibTransport()
        self.voice = voice
        self.model = model
        self.stt_model = stt_model
        self.prefs_path = Path(prefs_path) if prefs_path else self.home / "voice_prefs.json"
        self._call_audio_ready = False  # set only by a working CallAudioRoute in the worker session
        saved = self._read_prefs()
        if saved:
            # A saved user choice wins over the constructor (default) values.
            if "voice" in saved:
                self.voice = saved["voice"]
            if "stt_model" in saved:
                self.stt_model = saved["stt_model"]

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
        return bool(self._features("F1")) and bool(self._keys())

    def call_audio_ready(self) -> bool:
        return bool(self._call_audio_ready and self.available())

    # ---------- F1 preferences (voice-by-default, voice name, speech-to-text model) ----------
    def _read_prefs(self) -> dict[str, Any]:
        if not self.prefs_path.exists():
            return {}
        try:
            raw = json.loads(self.prefs_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, Any] = {}
        if isinstance(raw.get("auto_speak"), bool):
            out["auto_speak"] = raw["auto_speak"]
        if isinstance(raw.get("voice"), str) and _valid_voice(raw["voice"]):
            out["voice"] = raw["voice"]
        if isinstance(raw.get("stt_model"), str) and raw["stt_model"].strip():
            out["stt_model"] = raw["stt_model"].strip()[:80]
        return out

    def preferences(self) -> dict[str, Any]:
        prefs = dict(DEFAULT_PREFS, voice=self.voice, stt_model=self.stt_model)
        prefs.update(self._read_prefs())
        prefs["voice"] = self.voice
        prefs["stt_model"] = self.stt_model
        return prefs

    def set_preferences(self, patch: Any) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise VoiceError("bad_request", "preferences must be an object with auto_speak, voice or stt_model.")
        unknown = [str(k) for k in patch if k not in DEFAULT_PREFS]
        if unknown:
            raise VoiceError("bad_request", "Unknown voice setting(s): " + ", ".join(sorted(unknown)) + ".")
        prefs = self.preferences()
        for name, value in patch.items():
            if name == "auto_speak":
                if not isinstance(value, bool):
                    raise VoiceError("bad_request", "auto_speak must be true or false.")
                prefs["auto_speak"] = value
            elif name == "voice":
                if not isinstance(value, str) or not _valid_voice(value):
                    raise VoiceError("bad_request", "voice must be a short voice name such as marin, coral or alloy.")
                prefs["voice"] = value.strip().lower()
            elif name == "stt_model":
                if not isinstance(value, str) or not value.strip() or len(value) > 80 or any(ch.isspace() for ch in value.strip()):
                    raise VoiceError("bad_request", "stt_model must be one model name such as gpt-4o-mini-transcribe.")
                prefs["stt_model"] = value.strip()
        self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="voice-prefs-", suffix=".json", dir=str(self.prefs_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(prefs, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.prefs_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self.voice = prefs["voice"]
        self.stt_model = prefs["stt_model"]
        return prefs

    def status(self) -> dict[str, Any]:
        prefs = self.preferences()
        return {
            "available": self.available(), "natural_voice": True, "voice": prefs["voice"], "model": self.model,
            "call_audio_ready": self.call_audio_ready(),
            "stt_available": self.available(), "stt_model": prefs["stt_model"],
            "auto_speak": prefs["auto_speak"], "preferences": prefs,
            "note": "Neural TTS and speech-to-text use the OpenAI API key from Models. The two-way call audio route is a separate Windows worker-session component and is not built yet.",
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

    # ---------- F1 speech-to-text (OpenAI transcription endpoint) ----------
    def transcribe(self, path: str | Path | None, language: str | None = None, prompt: str | None = None) -> dict[str, Any]:
        """Turn a recorded audio file into text with the user's OpenAI key.

        Sends one multipart form to /v1/audio/transcriptions. No key means no transcription;
        there is no offline fallback. D3 failover tries the next OpenAI key on refusal.
        """
        if not path or not str(path).strip():
            raise VoiceError("bad_request", "There is no audio file to transcribe.")
        target = Path(str(path)).expanduser()
        if not target.is_file():
            raise VoiceError("not_found", f"Audio file not found: {target.name}")
        suffix = target.suffix.lower()
        mime = AUDIO_TYPES.get(suffix)
        if not mime:
            raise VoiceError("bad_request", "Audio must be mp3, wav, m4a, webm, ogg, flac or mp4.")
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise VoiceError("read_failed", f"The audio file could not be read: {type(exc).__name__}") from exc
        if not raw:
            raise VoiceError("bad_request", "The audio file is empty.")
        if len(raw) > MAX_AUDIO_BYTES:
            raise VoiceError("too_large", "The audio file is larger than 25 MB.")
        keys = self._keys()
        if not keys:
            raise VoiceError("no_voice_provider", "Speech-to-text needs an OpenAI key in Models. No offline speech-to-text fallback is used.")
        model = self.stt_model
        boundary = "----Jarvis" + uuid.uuid4().hex
        parts: list[bytes] = []

        def add_field(name: str, value: str) -> None:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))

        add_field("model", model)
        add_field("response_format", "json")
        if language and str(language).strip():
            add_field("language", str(language).strip()[:10])
        if prompt and str(prompt).strip():
            add_field("prompt", str(prompt).strip()[:1000])
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio{suffix}"\r\nContent-Type: {mime}\r\n\r\n'.encode("utf-8")
            + raw + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = RawBody(b"".join(parts), f"multipart/form-data; boundary={boundary}")
        failover = bool(self._features("D3"))
        refused: list[str] = []
        for index, key in enumerate(keys):
            headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "Jarvis-Desktop/0.1"}
            try:
                resp = self.transport.request("POST", TRANSCRIBE_URL, headers=headers, json_body=body, timeout=90.0)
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
            payload = resp.payload if isinstance(resp.payload, dict) else None
            text = str(payload.get("text") or "").strip() if payload is not None else (resp.text or "").strip()
            if not text:
                raise VoiceError("voice_failed", "The voice provider returned no text.")
            return {"ok": True, "text": text, "model": model, "source_bytes": len(raw), "key_index": index, "failover": index > 0}
        raise VoiceError("voice_failed", "All voice keys failed (" + ", ".join(refused) + ").")


def _valid_voice(name: Any) -> bool:
    text = str(name or "").strip().lower()
    return 2 <= len(text) <= 30 and all(ch.isalnum() or ch in "_-" for ch in text)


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
