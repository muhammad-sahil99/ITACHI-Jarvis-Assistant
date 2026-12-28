"""E2/E3 skill storage: named action sequences in skills.json.

The same file is read by the B6 target_plan lookup (site, name, steps), so
a recorded or taught skill shows up there too. Steps replay through the C#
harness, which keeps every approval and read-back check.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

MAX_SKILLS = 100
MAX_STEPS = 40
# An empty risk means the harness classifies the step when it runs.
RISKS = {"", "read", "write", "send", "call", "delete", "spend", "publish", "confirm"}
SLUG_RE = re.compile(r"[^a-z0-9]+")


class SkillError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(home: Path | str) -> Path:
    return Path(home) / "skills.json"


def load_skills(home: Path | str) -> list[dict[str, Any]]:
    path = _path(home)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SkillError("bad_file", "skills.json could not be read.") from exc
    items = raw.get("skills") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise SkillError("bad_file", "skills.json must contain a list of skills.")
    return [item for item in items if isinstance(item, dict)]


def save_skills(home: Path | str, skills: list[dict[str, Any]]) -> None:
    path = _path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="skills-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "skills": skills}, handle, indent=2, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def validate_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise SkillError("bad_request", "A skill name is required.")
    clean = " ".join(name.split())
    if len(clean) > 100 or any(ord(ch) < 32 for ch in clean):
        raise SkillError("bad_request", "Skill names are up to 100 characters with no control characters.")
    return clean


def validate_site(site: Any) -> str:
    if site in (None, ""):
        return ""
    if not isinstance(site, str):
        raise SkillError("bad_request", "site must be text.")
    clean = site.strip().lower().rstrip(".")
    if len(clean) > 200 or any(ord(ch) < 32 for ch in clean):
        raise SkillError("bad_request", "site is not valid.")
    return clean


def validate_steps(steps: Any, validate_method: Callable[[str], bool] | None = None) -> list[dict[str, Any]]:
    if not isinstance(steps, list) or not steps:
        raise SkillError("bad_request", "A skill needs between 1 and 40 steps.")
    if len(steps) > MAX_STEPS:
        raise SkillError("too_large", f"A skill can have at most {MAX_STEPS} steps.")
    out: list[dict[str, Any]] = []
    for index, step in enumerate(steps):
        where = f"Step {index + 1}"
        if not isinstance(step, dict):
            raise SkillError("bad_request", f"{where} must be an object.")
        method = step.get("method")
        if not isinstance(method, str) or not method.strip() or len(method) > 80:
            raise SkillError("bad_request", f"{where} needs a method.")
        method = method.strip().lower()
        if method == "skill.run":
            raise SkillError("bad_request", f"{where}: a skill cannot call skill.run.")
        if validate_method is not None and not validate_method(method):
            raise SkillError("unknown_method", f"{where}: unknown method '{method}'.")
        target = step.get("target") or ""
        if not isinstance(target, str) or len(target) > 300 or "\x00" in target:
            raise SkillError("bad_request", f"{where}: target must be text up to 300 characters.")
        args = step.get("args") or {}
        if not isinstance(args, dict):
            raise SkillError("bad_request", f"{where}: args must be an object.")
        try:
            encoded = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise SkillError("bad_request", f"{where}: args must be JSON data.") from exc
        if len(encoded) > 20_000:
            raise SkillError("too_large", f"{where}: args are too large.")
        expect = step.get("expect") or {}
        if not isinstance(expect, dict):
            raise SkillError("bad_request", f"{where}: expect must be an object.")
        risk = str(step.get("risk") or "").strip().lower()
        if risk not in RISKS:
            risk = "write"
        out.append({"method": method, "target": target.strip(), "args": args, "expect": expect, "risk": risk})
    return out


def _new_id(name: str, existing: list[dict[str, Any]]) -> str:
    base = SLUG_RE.sub("-", name.lower()).strip("-")[:32] or "skill"
    taken = {str(item.get("id") or "").lower() for item in existing}
    candidate = base
    counter = 2
    while candidate in taken:
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate


def get_skill(home: Path | str, name_or_id: Any) -> dict[str, Any] | None:
    wanted = str(name_or_id or "").strip().lower()
    if not wanted:
        return None
    for item in load_skills(home):
        if str(item.get("id") or "").lower() == wanted or str(item.get("name") or "").strip().lower() == wanted:
            return item
    return None


def record_skill(home: Path | str, name: Any, steps: Any, site: Any = "", goal: Any = "", source: str = "manual",
                 overwrite: bool = False, validate_method: Callable[[str], bool] | None = None) -> dict[str, Any]:
    clean_name = validate_name(name)
    clean_site = validate_site(site)
    clean_steps = validate_steps(steps, validate_method)
    clean_goal = ""
    if goal not in (None, ""):
        if not isinstance(goal, str) or len(goal) > 1000 or "\x00" in goal:
            raise SkillError("bad_request", "goal must be text up to 1000 characters.")
        clean_goal = goal.strip()
    skills = load_skills(home)
    existing_index = next((i for i, item in enumerate(skills) if str(item.get("name") or "").strip().lower() == clean_name.lower()), None)
    now = _now()
    if existing_index is not None:
        if not overwrite:
            raise SkillError("exists", f"A skill named '{clean_name}' already exists. Set overwrite true to replace it.")
        previous = skills[existing_index]
        item = {
            "id": str(previous.get("id") or _new_id(clean_name, skills)), "name": clean_name, "site": clean_site,
            "goal": clean_goal, "source": str(source or "manual")[:40], "steps": clean_steps,
            "created_at": str(previous.get("created_at") or now), "updated_at": now,
        }
        skills[existing_index] = item
    else:
        if len(skills) >= MAX_SKILLS:
            raise SkillError("too_many", f"At most {MAX_SKILLS} skills can be saved. Delete one first.")
        item = {
            "id": _new_id(clean_name, skills), "name": clean_name, "site": clean_site, "goal": clean_goal,
            "source": str(source or "manual")[:40], "steps": clean_steps, "created_at": now, "updated_at": now,
        }
        skills.append(item)
    save_skills(home, skills)
    return item


def delete_skill(home: Path | str, name_or_id: Any) -> dict[str, Any] | None:
    wanted = str(name_or_id or "").strip().lower()
    skills = load_skills(home)
    for index, item in enumerate(skills):
        if str(item.get("id") or "").lower() == wanted or str(item.get("name") or "").strip().lower() == wanted:
            removed = skills.pop(index)
            save_skills(home, skills)
            return removed
    return None
