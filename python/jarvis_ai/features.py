"""Feature switches for JARVIS. One small JSON file: features.json in JARVIS_HOME.

A switch is a kill switch: true means the feature is enabled. Defaults follow the
audit: features that exist today are on, missing features start off, and the group
that builds a feature turns its switch on together with its tests.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .config import jarvis_home

# Audit status: DONE (C1, C4, C5, D1) + PARTIAL = has working code today -> on.
_ON_TODAY = (
    "A1 A2 A3 A4 A5 A6 A7 A8 B1 B2 B3 B4 B5 B6 B7 C1 C2 C3 C4 C5 C6 D1 D2 D3 D4 E1 E2 E3 E4 E5 E6 "
    "F1 F2 F3 F4 G1 G2 G3 G4 H1 H2 H3 H4 H5 H6 H7 H8 I1 I2 J1 J4 J5 J6 "
    "K1 K2 K3 K4 K5 K6 K7 K8 K9 K10 K11 K12 K13 K14"
)
# Audit status: MISSING = no code today -> off until its group is built.
_OFF_TODAY = (
    "J2 J3"
)

DEFAULT_FEATURES: dict[str, bool] = {fid: True for fid in _ON_TODAY.split()} | {fid: False for fid in _OFF_TODAY.split()}


class FeatureError(ValueError):
    """A switch name or the features.json file is not valid."""


class FeatureStore:
    VERSION = 1

    def __init__(self, home: Path | str | None = None):
        self.home = Path(home) if home is not None else jarvis_home()
        self.path = self.home / "features.json"

    def _file_features(self) -> dict[str, bool] | None:
        if not self.path.exists():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FeatureError("features.json could not be read as JSON.") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("features"), dict):
            raise FeatureError("features.json must be an object with a features object.")
        return {str(k): v for k, v in raw["features"].items() if isinstance(v, bool)}

    def load(self) -> dict[str, bool]:
        """All known switches: defaults with the saved values on top."""
        out = dict(DEFAULT_FEATURES)
        saved = self._file_features()
        if saved is not None:
            for fid in out:
                if fid in saved:
                    out[fid] = saved[fid]
        return out

    def is_enabled(self, feature_id: str) -> bool:
        return self.load().get(str(feature_id or "").strip().upper(), False)

    def set(self, feature_id: str, enabled: bool) -> dict[str, bool]:
        fid = str(feature_id or "").strip().upper()
        if fid not in DEFAULT_FEATURES:
            raise FeatureError(f"Unknown feature switch: {feature_id}")
        if not isinstance(enabled, bool):
            raise FeatureError("A switch value must be true or false.")
        current = self.load()
        current[fid] = enabled
        self._write(current)
        return current

    def ensure(self) -> dict[str, bool]:
        """Write defaults for any switch that is missing from the file. Never reset a user value."""
        saved = self._file_features()
        current = self.load()
        if saved is None or any(fid not in saved for fid in DEFAULT_FEATURES):
            self._write(current)
        return current

    def _write(self, features: dict[str, bool]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="features-", suffix=".json", dir=str(self.home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": self.VERSION, "features": features}, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def snapshot(self) -> dict[str, Any]:
        return {"version": self.VERSION, "features": self.load()}
