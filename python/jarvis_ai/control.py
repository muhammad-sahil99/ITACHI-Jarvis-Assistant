"""F4: the AI-controlled Control Center and an honest sandbox report.

ui.open lets an agent ask the desktop app to show one named panel. The app owns the
screen; this module only validates the name and reports the sandbox facts it can see.
Nothing here starts, stops or installs Docker or WSL.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any, Mapping

VIEWS: dict[str, dict[str, str]] = {
    "chat": {"title": "Chat", "description": "Talk to Chef and watch the reactor HUD."},
    "agents": {"title": "Agents", "description": "Live state of Chef and each agent."},
    "teams": {"title": "Teams", "description": "Team boards, leaders and task order."},
    "terminal": {"title": "Terminal", "description": "The persistent terminal session."},
    "memory": {"title": "Memory", "description": "Shared and private memory entries."},
    "skills": {"title": "Skills", "description": "Saved skills and replay."},
    "connectors": {"title": "Connectors", "description": "Connected services and their state."},
    "models": {"title": "Models", "description": "Model providers, keys and routing."},
    "usage": {"title": "Usage", "description": "Quota, requests and cost."},
    "activity": {"title": "Activity", "description": "The live event log."},
    "permissions": {"title": "Permissions", "description": "Role tool permissions and limits."},
    "sandbox": {"title": "Sandbox", "description": "What this machine offers for isolation."},
    "hardware": {"title": "Hardware", "description": "CPU, memory, disk, temperatures, fans, voltages and GPU."},
    "business": {"title": "Business", "description": "Leads, quotes, invoices, orders and follow-ups."},
}

_ALIASES = {
    "provider": "models", "providers": "models", "team": "teams", "agent": "agents",
    "control": "permissions", "control_center": "permissions", "memory_view": "memory",
    "log": "activity", "logs": "activity",
}


class ControlError(ValueError):
    """A requested view name is not known."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def normalize_view(name: Any) -> str:
    view = str(name or "").strip().lower().replace(" ", "_").replace("-", "_")
    view = _ALIASES.get(view, view)
    if not view:
        raise ControlError("A view name is required. Known views: " + ", ".join(VIEWS) + ".")
    if view not in VIEWS:
        raise ControlError(f"Unknown view '{name}'. Known views: " + ", ".join(VIEWS) + ".")
    return view


def view_list() -> list[dict[str, str]]:
    return [{"id": key, "title": value["title"], "description": value["description"]} for key, value in VIEWS.items()]


def sandbox_status(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Report what is on this machine. Missing items are listed as warnings, never faked."""
    env = os.environ if env is None else env
    is_windows = sys.platform.startswith("win")
    docker_cli = shutil.which("docker") is not None
    docker_desktop = False
    if is_windows:
        for base in (env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("LOCALAPPDATA")):
            if base and (Path(base) / "Docker" / "Docker" / "Docker Desktop.exe").is_file():
                docker_desktop = True
                break
    wsl = shutil.which("wsl") is not None if is_windows else False
    browsers_env = str(env.get("PLAYWRIGHT_BROWSERS_PATH") or "")
    isolated_browser = bool(browsers_env) and Path(browsers_env).exists()
    warnings: list[str] = []
    if not docker_cli and not docker_desktop:
        warnings.append("Docker Desktop was not found. Container sandboxes are not available.")
    if not wsl:
        warnings.append("WSL was not found (or this is not Windows). WSL sandboxes are not available.")
    if not isolated_browser:
        warnings.append("No bundled Chromium folder was found. Browser connectors use the normal Playwright profile.")
    return {
        "platform": sys.platform,
        "docker": {"cli": docker_cli, "desktop": docker_desktop},
        "wsl": wsl,
        "isolated_browser_profile": isolated_browser,
        "worker_session": False,
        "warnings": warnings,
        "managed": False,
        "note": "JARVIS only reports what it finds. It does not start, stop or manage Docker or WSL. A separate Windows worker session is not built.",
    }
