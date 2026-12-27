"""Versioned, backed-up migration of user data in JARVIS_HOME.

The data version lives in data_version.json. Before a step runs, the files it may
change are copied to backups/<from>-to-<to>-<time>/. If a step fails, the copied
files are restored and the old version stays, so a bad step never loses user data.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import ConfigStore, normalize_config
from .features import FeatureStore

DATA_VERSION = 2
BACKUP_FILES = ("providers.json", "quota_state.json", "connector-secrets.json", "features.json", "vault.json", "vault.key")


class MigrationError(RuntimeError):
    """A migration step failed. The previous data was restored."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _raw_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 0}
    if not isinstance(raw, dict) or not isinstance(raw.get("version"), int):
        return {"version": 0}
    return raw


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="data-version-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _backup(home: Path, name: str) -> tuple[Path | None, set[str]]:
    present = [f for f in BACKUP_FILES if (home / f).exists()]
    if not present:
        return None, set()
    folder = home / "backups" / name
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    for f in present:
        dst = folder / f
        shutil.copy2(home / f, dst)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
    return folder, set(present)


def _restore(home: Path, folder: Path | None, present: set[str]) -> None:
    if folder is not None and folder.exists():
        for name in present:
            src = folder / name
            if src.exists():
                shutil.copy2(src, home / name)
    # Remove files the failed step created; they did not exist before it ran.
    for name in BACKUP_FILES:
        target = home / name
        if name not in present and target.exists():
            try:
                target.unlink()
            except OSError:
                pass


def _migrate_to_v1(home: Path) -> None:
    """Baseline: write feature switches and normalize providers.json through the v1 rules."""
    FeatureStore(home).ensure()
    path = home / "providers.json"
    if not path.exists():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrationError("providers.json is not valid JSON.") from exc
    if not isinstance(raw, dict):
        raise MigrationError("providers.json must be a JSON object.")
    clean = normalize_config(raw)
    if clean != raw:
        ConfigStore(home).save(clean)


def _migrate_to_v2(home: Path) -> None:
    """Move provider keys and connector tokens into the encrypted vault (feature H5).

    When the H5 switch is off, the files stay as they are. Turning H5 on later
    runs this same move at sidecar start or on the features.set call.
    """
    if not FeatureStore(home).is_enabled("H5"):
        return
    from .vault import encrypt_existing_secrets

    encrypt_existing_secrets(home)


MIGRATIONS: list[tuple[int, str, Callable[[Path], None]]] = [
    (1, "baseline: add feature switches and normalize providers.json", _migrate_to_v1),
    (2, "encrypted vault for provider keys and connector tokens (H5)", _migrate_to_v2),
]


def run_migrations(home: Path | str) -> dict[str, Any]:
    """Bring user data up to DATA_VERSION. Safe to call on every start."""
    home = Path(home)
    state_path = home / "data_version.json"
    state = _raw_state(state_path)
    current = int(state.get("version") or 0)
    result: dict[str, Any] = {"version": current, "target": DATA_VERSION, "migrated": False, "steps": []}
    if current >= DATA_VERSION:
        return result  # already current (or made by a newer version: never downgrade)
    home.mkdir(parents=True, exist_ok=True)
    for target, name, step in MIGRATIONS:
        if target <= current:
            continue
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder, present = _backup(home, f"v{current}-to-v{target}-{stamp}")
        try:
            step(home)
        except Exception as exc:
            _restore(home, folder, present)
            raise MigrationError(f"Data migration to version {target} failed. The previous data was restored.") from exc
        current = target
        done = {"version": target, "name": name, "backup": folder.name if folder else None, "at": _now()}
        state = {"version": current, "updated_at": done["at"], "history": list(state.get("history") or []) + [done]}
        _write_state(state_path, state)
        result.update({"version": current, "migrated": True})
        result["steps"].append(done)
    if result["steps"] and FeatureStore(home).is_enabled("H5"):
        from .vault import scrub_backups

        scrub_backups(home)
    return result
