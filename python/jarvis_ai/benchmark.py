"""J6: benchmark harness. Runs real local tasks through the sidecar and counts the
ones whose read-back check passed.

Each task does real work (writes a file, searches it, runs a shell command, saves a
skill, shows a holo panel, reads hardware) and then calls the same verify route the
agent uses. A task counts only when both the action and the read-back say ok.
The result is a verified completion rate for this machine at this moment. It does not
measure model-driven goal completion; the model is not in this loop.

CLI: python -m jarvis_ai.benchmark [--home DIR] [--keep]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import jarvis_home

# Product goal from the audit: at least 70% of tasks verified.
GOAL_RATE = 0.70
MAX_RUNS = 10


class BenchmarkError(ValueError):
    """The benchmark request is not valid."""


@dataclass
class TaskResult:
    id: str
    goal: str
    status: str  # verified, failed, skipped
    detail: str = ""
    seconds: float = 0.0
    checks: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "goal": self.goal, "status": self.status, "detail": self.detail,
                "seconds": round(self.seconds, 3), "checks": self.checks}


class BenchmarkRunner:
    def __init__(self, dispatch: Callable[[str, dict[str, Any]], Any], home: Path | str | None = None, keep: bool = False):
        self._dispatch = dispatch
        self.home = Path(home) if home is not None else jarvis_home()
        self.path = self.home / "benchmarks.json"
        self.keep = keep

    # ---------- report storage ----------
    def _read_runs(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        runs = raw.get("runs") if isinstance(raw, dict) else None
        return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []

    def _save_run(self, run: dict[str, Any]) -> None:
        runs = (self._read_runs() + [run])[-MAX_RUNS:]
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"version": 1, "runs": runs}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def history(self) -> list[dict[str, Any]]:
        return self._read_runs()

    # ---------- tasks ----------
    def _call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self._dispatch(method, params or {})
        if not isinstance(result, dict):
            raise BenchmarkError(f"{method} did not return an object.")
        return result

    def _action(self, method: str, args: dict[str, Any], expect: dict[str, Any] | None = None) -> tuple[bool, str]:
        """Run one real action and its real read-back. Returns (verified, detail)."""
        executed = self._call("automation.execute", {"method": method, "args": args})
        if executed.get("ok") is False:
            return False, "action failed: " + str(executed.get("error") or executed.get("message") or "not ok")
        verify = self._call("automation.verify", {"method": method.split(".", 1)[0], "args": {
            "method": method, "call_args": args, "expect": expect or {}, "evidence": executed,
        }})
        if verify.get("verified") is True:
            return True, "read-back verified"
        failed = [str(c.get("name")) for c in verify.get("checks") or [] if not c.get("ok")]
        return False, "read-back failed: " + (", ".join(failed) or "not verified")

    def _feature(self, fid: str) -> bool:
        return bool(self._call("features.get").get("features", {}).get(fid))

    def _cleanup_skill(self, name: str) -> None:
        try:
            self._call("skills.delete", {"name": name})
        except Exception:
            pass

    def _task_file_write(self, work: Path) -> TaskResult:
        token = "jarvis-bench-" + uuid.uuid4().hex[:8]
        target = work / "roundtrip.txt"
        text = f"benchmark line one\n{token}\n"
        verified, detail = self._action("file.write", {"path": str(target), "content": text, "make_dirs": True})
        if verified and target.read_text(encoding="utf-8") != text:
            return TaskResult("file.roundtrip", "Write a text file and read it back from disk", "failed", "the file on disk does not match the written text")
        return TaskResult("file.roundtrip", "Write a text file and read it back from disk", "verified" if verified else "failed", detail, checks=["file.write", "automation.verify"])

    def _task_file_search(self, work: Path) -> TaskResult:
        token = "needle-" + uuid.uuid4().hex[:8]
        target = work / "search-source.txt"
        self._call("automation.execute", {"method": "file.write", "args": {"path": str(target), "content": f"alpha\n{token}\nomega\n"}})
        verified, detail = self._action("file.search", {"root": str(work), "text": token})
        return TaskResult("file.search", "Create a file, find a word in it and re-check each hit", "verified" if verified else "failed", detail, checks=["file.search", "automation.verify"])

    def _task_terminal_echo(self, _work: Path) -> TaskResult:
        session = "bench-" + uuid.uuid4().hex[:6]
        token = "jarvis-bench-ok"
        args = {"session": session, "command": "echo " + token, "timeout_s": 15}
        try:
            verified, detail = self._action("terminal.run", args, {"exit_code": 0, "output_contains": token})
            return TaskResult("terminal.echo", "Run a shell command, then check the recorded exit code and output", "verified" if verified else "failed", detail, checks=["terminal.run", "automation.verify"])
        finally:
            try:
                self._call("automation.execute", {"method": "terminal.stop", "args": {"session": session}})
            except Exception:
                pass

    def _task_skill_save(self, _work: Path) -> TaskResult:
        name = "bench-probe-" + uuid.uuid4().hex[:6]
        steps = [{"method": "terminal.run", "args": {"command": "echo bench"}, "target": "benchmark probe"}]
        try:
            saved = self._call("skills.record", {"name": name, "steps": steps, "site": "", "goal": "benchmark probe", "source": "manual", "overwrite": True})
            if saved.get("ok") is not True:
                return TaskResult("skill.save", "Save a skill, read it back and delete the test skill", "failed", "skills.record did not say ok")
            got = self._call("skills.get", {"name": name})
            skill = got.get("skill") or {}
            same = [s.get("method") for s in skill.get("steps") or []] == ["terminal.run"]
            listed = any(item.get("name") == name for item in self._call("skills.list").get("skills") or [])
            ok = same and listed
            return TaskResult("skill.save", "Save a skill, read it back and delete the test skill", "verified" if ok else "failed", "read-back verified" if ok else "saved skill did not match on read-back", checks=["skills.record", "skills.get", "skills.list"])
        finally:
            self._cleanup_skill(name)

    def _task_holo_panel(self, _work: Path) -> TaskResult:
        shown = self._call("holo.show", {"title": "Benchmark probe", "summary": "J6 benchmark", "points": ["one", "two"], "kind": "explain", "source": "benchmark"})
        panel = shown.get("panel") or {}
        panels = self._call("holo.list").get("panels") or []
        ok = bool(panel.get("id")) and any(item.get("id") == panel.get("id") and item.get("title") == "Benchmark probe" for item in panels)
        return TaskResult("holo.panel", "Show a holo panel and find it again in the panel list", "verified" if ok else "failed", "read-back verified" if ok else "panel was not in the list", checks=["holo.show", "holo.list"])

    def _task_hardware(self, _work: Path) -> TaskResult:
        if not self._feature("I1"):
            return TaskResult("hardware.read", "Read CPU, memory and disk facts from this machine", "skipped", "I1 switch is off")
        data = self._call("hardware.status")
        res = data.get("resources") or {}
        mem = res.get("memory") or {}
        ok = (data.get("ok") is True and int(res.get("cpu_count") or 0) >= 1
              and float(mem.get("total_gb") or 0) > 0 and len(res.get("disks") or []) >= 1)
        return TaskResult("hardware.read", "Read CPU, memory and disk facts from this machine", "verified" if ok else "failed", "real readings returned" if ok else "snapshot lacks resources", checks=["hardware.status"])

    # ---------- runner ----------
    def run(self) -> dict[str, Any]:
        started = datetime.now(timezone.utc).isoformat(timespec="seconds")
        work_dir = Path(tempfile.mkdtemp(prefix="jarvis-bench-"))
        results: list[TaskResult] = []
        tasks: list[tuple[str, Callable[[Path], TaskResult]]] = [
            ("file.roundtrip", self._task_file_write),
            ("file.search", self._task_file_search),
            ("terminal.echo", self._task_terminal_echo),
            ("skill.save", self._task_skill_save),
            ("holo.panel", self._task_holo_panel),
            ("hardware.read", self._task_hardware),
        ]
        for _id, fn in tasks:
            t0 = time.perf_counter()
            try:
                result = fn(work_dir)
            except Exception as exc:  # an error is an honest failed task, not a crash
                result = TaskResult(_id, _id, "failed", f"{type(exc).__name__}: {exc}")
            result.seconds = time.perf_counter() - t0
            results.append(result)
        if not self.keep:
            import shutil
            shutil.rmtree(work_dir, ignore_errors=True)
        counted = [r for r in results if r.status in ("verified", "failed")]
        verified = sum(1 for r in counted if r.status == "verified")
        rate = round(verified / len(counted), 4) if counted else None
        report = {
            "ok": True,
            "method": "benchmark.run",
            "ran_at": started,
            "goal_rate": GOAL_RATE,
            "total": len(counted),
            "verified": verified,
            "failed": len(counted) - verified,
            "skipped": len(results) - len(counted),
            "completion_rate": rate,
            "meets_goal": (rate is not None and rate >= GOAL_RATE),
            "note": "Local verified tool tasks. This does not measure model-driven goal completion.",
            "results": [r.as_dict() for r in results],
        }
        self._save_run({k: report[k] for k in ("ran_at", "goal_rate", "total", "verified", "failed", "skipped", "completion_rate", "meets_goal", "results")})
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS benchmark harness (J6)")
    parser.add_argument("--home", default=None)
    parser.add_argument("--keep", action="store_true", help="keep the temporary work files")
    args = parser.parse_args(argv)
    # Import here so the CLI does not load the sidecar for other uses.
    from .sidecar import Dispatcher
    disp = Dispatcher(args.home)
    report = BenchmarkRunner(disp.dispatch, home=disp.home, keep=args.keep).run()
    print(json.dumps(report, indent=2))
    return 0 if report["meets_goal"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
