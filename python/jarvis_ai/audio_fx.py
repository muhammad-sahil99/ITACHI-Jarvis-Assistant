"""F2: local sound effects for the cockpit. Short WAV tones made with the standard library.

The desktop app plays these WAV files with the Windows sound API. No download and no
third-party audio package is needed. The tones are generated once into JARVIS_HOME/sounds.
"""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Any

SAMPLE_RATE = 22050
AMPLITUDE = 0.24

# name -> list of (start seconds, length seconds, frequency Hz)
SOUND_SPECS: dict[str, list[tuple[float, float, float]]] = {
    "listen": [(0.0, 0.09, 660.0), (0.10, 0.09, 990.0)],
    "done": [(0.0, 0.10, 880.0), (0.10, 0.14, 1320.0)],
    "alert": [(0.0, 0.12, 520.0), (0.16, 0.12, 520.0)],
    "error": [(0.0, 0.16, 330.0), (0.18, 0.20, 247.0)],
}

SOUND_NAMES = tuple(SOUND_SPECS)


def render_wav(name: str) -> bytes:
    """Return the PCM WAV bytes for one named effect."""
    if name not in SOUND_SPECS:
        raise ValueError(f"Unknown sound: {name}")
    tones = SOUND_SPECS[name]
    total = max(start + length for start, length, _freq in tones)
    frames = [0.0] * int(total * SAMPLE_RATE)
    for start, length, freq in tones:
        begin = int(start * SAMPLE_RATE)
        count = int(length * SAMPLE_RATE)
        fade = max(1, int(0.012 * SAMPLE_RATE))
        for i in range(count):
            if begin + i >= len(frames):
                break
            env = min(1.0, i / fade, (count - 1 - i) / fade)
            frames[begin + i] += AMPLITUDE * env * math.sin(2.0 * math.pi * freq * i / SAMPLE_RATE)
    samples = b"".join(struct.pack("<h", max(-32767, min(32767, int(value * 32767)))) for value in frames)
    import io

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(samples)
    return buffer.getvalue()


def ensure_sounds(home: Path | str) -> list[dict[str, Any]]:
    """Write any missing WAV file under <home>/sounds. Existing valid files are kept."""
    folder = Path(home) / "sounds"
    folder.mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    for name in SOUND_NAMES:
        path = folder / f"{name}.wav"
        if not path.is_file() or path.stat().st_size == 0:
            path.write_bytes(render_wav(name))
        out.append({"name": name, "path": str(path), "bytes": path.stat().st_size})
    return out
