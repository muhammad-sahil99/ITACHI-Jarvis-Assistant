"""K14 local speech-to-text with the Windows built-in recognizer (System.Speech).

Technique follows OpenSkydive-Windows (MIT, Copyright (c) 2026 cyanseek): use the
installed Windows desktop recognizer, a short command grammar next to dictation,
a short end-silence timeout (430 ms) and a confidence gate, so one short request
is recognised on the PC with no key, no upload and no cloud round trip.

This module builds a PowerShell script, runs it with the default microphone and
reads one JSON line. It runs only on Windows; the Python side is tested on Linux
with a fake runner.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from typing import Any

DEFAULT_CULTURE = "en-US"
DEFAULT_SECONDS = 8.0
MAX_SECONDS = 30.0
DEFAULT_END_SILENCE_MS = 430
DEFAULT_AMBIGUOUS_MS = 770
DEFAULT_MIN_CONFIDENCE = 0.65
MAX_COMMANDS = 100
CULTURE_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}$")

_SPEECH_PS = r"""
$ErrorActionPreference = 'Stop'
try {
  Add-Type -AssemblyName System.Speech
  $p = [Console]::In.ReadToEnd() | ConvertFrom-Json
  $culture = [string]$p.culture
  $installed = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
  $info = $null
  foreach ($r in $installed) { if ($r.Culture.Name -like "$culture*") { $info = $r; break } }
  if ($null -eq $info) { @{ ok = $false; code = 'no_recognizer'; error = "No Windows speech recognizer for $culture is installed." } | ConvertTo-Json -Compress; return }
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine -ArgumentList $info
  try {
    $commands = @($p.commands)
    if ($commands.Count -gt 0) {
      $choices = New-Object System.Speech.Recognition.Choices
      foreach ($c in $commands) { $choices.Add([string]$c) }
      $builder = New-Object System.Speech.Recognition.GrammarBuilder
      $builder.Culture = $info.Culture
      $builder.Append($choices)
      $engine.LoadGrammar((New-Object System.Speech.Recognition.Grammar -ArgumentList $builder))
    }
    $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
    $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds([int]$p.end_silence_ms)
    $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromMilliseconds([int]$p.end_silence_ambiguous_ms)
    $engine.SetInputToDefaultAudioDevice()
    $result = $engine.Recognize([TimeSpan]::FromMilliseconds([int]$p.seconds * 1000))
    if ($null -eq $result) {
      @{ ok = $true; heard = $false; culture = $info.Culture.Name } | ConvertTo-Json -Compress
    } else {
      @{ ok = $true; heard = $true; text = [string]$result.Text; confidence = [double]$result.Confidence; culture = $info.Culture.Name } | ConvertTo-Json -Compress
    }
  } finally {
    $engine.Dispose()
  }
} catch {
  @{ ok = $false; code = 'speech_failed'; error = [string]$_.Exception.Message } | ConvertTo-Json -Compress
}
"""


class LocalSpeechError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def build_payload(seconds: Any = DEFAULT_SECONDS, commands: Any = None, culture: Any = DEFAULT_CULTURE,
                  end_silence_ms: Any = DEFAULT_END_SILENCE_MS, min_confidence: Any = DEFAULT_MIN_CONFIDENCE) -> dict[str, Any]:
    """Check the arguments and build the JSON payload for the PowerShell helper."""
    cult = str(culture or DEFAULT_CULTURE).strip()
    if not CULTURE_RE.match(cult):
        raise LocalSpeechError("bad_request", "culture must be a language tag such as en-US.")
    try:
        secs = float(seconds)
    except (TypeError, ValueError) as exc:
        raise LocalSpeechError("bad_request", "seconds must be a number.") from exc
    if not (1.0 <= secs <= MAX_SECONDS):
        raise LocalSpeechError("bad_request", f"seconds must be between 1 and {MAX_SECONDS:g}.")
    try:
        silence = int(end_silence_ms)
        confidence = float(min_confidence)
    except (TypeError, ValueError) as exc:
        raise LocalSpeechError("bad_request", "end_silence_ms and min_confidence must be numbers.") from exc
    if not (100 <= silence <= 3000):
        raise LocalSpeechError("bad_request", "end_silence_ms must be between 100 and 3000.")
    if not (0.0 <= confidence <= 1.0):
        raise LocalSpeechError("bad_request", "min_confidence must be between 0 and 1.")
    words: list[str] = []
    if commands is not None:
        if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
            raise LocalSpeechError("bad_request", f"commands must be a list of up to {MAX_COMMANDS} phrases.")
        for phrase in commands:
            clean = " ".join(str(phrase or "").split())
            if not clean or len(clean) > 80 or any(ord(ch) < 32 for ch in clean):
                raise LocalSpeechError("bad_request", "Each command phrase must be 1 to 80 printable characters.")
            words.append(clean)
    return {
        "culture": cult, "seconds": secs, "end_silence_ms": silence,
        "end_silence_ambiguous_ms": DEFAULT_AMBIGUOUS_MS, "commands": words,
    }


def parse_speech_output(text: str) -> dict[str, Any]:
    """Read the helper's JSON line (the last line that starts with '{')."""
    for line in reversed([item.strip() for item in str(text or "").splitlines() if item.strip()]):
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise LocalSpeechError("speech_failed", "The Windows speech recognizer did not return a result.")


class LocalSpeech:
    """One short spoken request, recognised on this PC with the Windows recognizer."""

    def __init__(self, platform_name: str | None = None, runner: Any = None, timeout: float = 45.0):
        self._platform = os.name if platform_name is None else platform_name
        self._runner = runner or subprocess.run
        self.timeout = float(timeout)

    def listen(self, seconds: Any = DEFAULT_SECONDS, commands: Any = None, culture: Any = DEFAULT_CULTURE,
               end_silence_ms: Any = DEFAULT_END_SILENCE_MS, min_confidence: Any = DEFAULT_MIN_CONFIDENCE) -> dict[str, Any]:
        if self._platform != "nt":
            raise LocalSpeechError("unsupported_platform", "Local Windows speech recognition runs only on Windows.")
        payload = build_payload(seconds, commands, culture, end_silence_ms, min_confidence)
        encoded = base64.b64encode(_SPEECH_PS.encode("utf-16-le")).decode("ascii")
        try:
            proc = self._runner(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", encoded],
                input=json.dumps(payload), capture_output=True, text=True, timeout=self.timeout,
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as exc:
            raise LocalSpeechError("speech_unavailable", "PowerShell was not found, so local speech recognition cannot start.") from exc
        except subprocess.TimeoutExpired as exc:
            raise LocalSpeechError("speech_timeout", f"The speech recognizer did not finish in {self.timeout:g} seconds.") from exc
        except (OSError, ValueError) as exc:
            raise LocalSpeechError("speech_failed", f"The speech recognizer could not start: {type(exc).__name__}") from exc
        result = parse_speech_output(proc.stdout or "")
        if not result.get("ok"):
            code = str(result.get("code") or "speech_failed")
            if code not in ("no_recognizer", "speech_failed"):
                code = "speech_failed"
            raise LocalSpeechError(code, str(result.get("error") or "Windows speech recognition failed.")[:300])
        culture_used = str(result.get("culture") or payload["culture"])
        heard = bool(result.get("heard"))
        if not heard:
            return {"ok": True, "engine": "windows-system-speech", "heard": False, "text": "", "confidence": 0.0,
                    "accepted": False, "culture": culture_used, "seconds": payload["seconds"]}
        text = " ".join(str(result.get("text") or "").split())[:1000]
        try:
            confidence = max(0.0, min(1.0, float(result.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            confidence = 0.0
        accepted = bool(text) and confidence >= float(min_confidence)
        return {"ok": True, "engine": "windows-system-speech", "heard": True, "text": text,
                "confidence": round(confidence, 3), "accepted": accepted, "culture": culture_used,
                "seconds": payload["seconds"], "min_confidence": float(min_confidence)}
