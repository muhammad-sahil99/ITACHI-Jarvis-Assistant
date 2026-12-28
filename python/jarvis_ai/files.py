"""A5/A6 file actions with read-back, safe paths and Recycle Bin delete.

All file work is real disk work. Delete sends items to the Recycle Bin
(Windows SHFileOperationW) or the freedesktop trash on Linux. System
locations and drive roots are refused for destructive actions.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import shutil
import tempfile
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_READ_BYTES = 2_000_000
MAX_WRITE_BYTES = 2_000_000
MAX_LINE_RANGE = 400
MAX_LIST = 500
MAX_SEARCH_RESULTS = 100
MAX_SEARCH_FILES = 5000
MAX_SEARCH_FILE_BYTES = 1_000_000
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache", ".idea", ".vs"}


class FileActionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _abs(raw: Any) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise FileActionError("bad_request", "A file path is required.")
    if "\x00" in raw or len(raw) > 4096:
        raise FileActionError("bad_request", "The file path is not valid.")
    p = Path(raw.strip()).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return p.resolve(strict=False)


def _protected(path: Path) -> bool:
    """Locations that must never be deleted, moved or renamed by an agent."""
    p = path.resolve(strict=False)
    anchors = {Path(p.anchor).resolve(strict=False)} if p.anchor else set()
    roots = {Path("/"), Path("/bin"), Path("/boot"), Path("/dev"), Path("/etc"), Path("/lib"), Path("/lib64"),
             Path("/opt"), Path("/proc"), Path("/root"), Path("/sbin"), Path("/srv"), Path("/sys"), Path("/usr"), Path("/var")}
    if p in anchors or p in roots:
        return True
    home = Path.home().resolve(strict=False)
    if p == home:
        return True
    env_roots = [os.environ.get(k, "") for k in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")]
    for raw in env_roots:
        if raw:
            try:
                env_path = Path(raw).resolve(strict=False)
            except OSError:
                continue
            if p == env_path or env_path in p.parents:
                return True
    # A user's home top-level known folders stay protected as whole targets.
    protected_names = {"windows", "program files", "program files (x86)", "programdata", "system32", "users"}
    if p.parent == home or p.parent == home.parent:
        if p.name.lower() in protected_names and (p.name.lower() != "users" or p == home):
            return True
    if len(p.parents) <= 1 and p.parent == home.parent:
        # Do not touch other users' home folders or the users root.
        return True
    return False


def _check_writable(path: Path) -> None:
    if _protected(path.parent) or _protected(path):
        raise FileActionError("protected_path", "That location is protected and cannot be changed.")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _read_bytes(path: Path, limit: int = MAX_READ_BYTES) -> bytes:
    if not path.exists():
        raise FileActionError("not_found", f"File not found: {path.name}")
    if not path.is_file():
        raise FileActionError("not_a_file", f"Not a file: {path.name}")
    if path.stat().st_size > limit:
        raise FileActionError("too_large", f"The file is larger than {limit} bytes.")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise FileActionError("read_failed", f"Could not read {path.name}: {type(exc).__name__}") from exc


def _decode_text(data: bytes, name: str) -> str:
    if b"\x00" in data[:8192]:
        raise FileActionError("binary_file", f"{name} looks like a binary file.")
    return data.decode("utf-8", errors="replace")


def _atomic_write(path: Path, text: str) -> bytes:
    data = text.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise FileActionError("too_large", f"Content is larger than {MAX_WRITE_BYTES} bytes.")
    fd, tmp = tempfile.mkstemp(prefix=".jarvis-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if path.exists():
            try:
                os.chmod(tmp, path.stat().st_mode & 0o7777)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return data


def _clean_content(content: Any, field: str = "content") -> str:
    if not isinstance(content, str):
        raise FileActionError("bad_request", f"{field} must be text.")
    if "\x00" in content:
        raise FileActionError("bad_request", f"{field} contains a null character.")
    if len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise FileActionError("too_large", f"{field} is larger than {MAX_WRITE_BYTES} bytes.")
    return content


# ---------- actions ----------

def read_file(path: Any, start_line: Any = None, end_line: Any = None) -> dict[str, Any]:
    target = _abs(path)
    data = _read_bytes(target)
    text = _decode_text(data, target.name)
    lines = text.splitlines()
    total = len(lines)
    try:
        start = 1 if start_line in (None, "") else int(start_line)
        end = total if end_line in (None, "") else int(end_line)
    except (TypeError, ValueError) as exc:
        raise FileActionError("bad_request", "Line numbers must be integers.") from exc
    if start < 1 or end < start:
        raise FileActionError("bad_request", "Line range must start at 1 and end at or after the start.")
    truncated = False
    if end > start + MAX_LINE_RANGE - 1:
        end = start + MAX_LINE_RANGE - 1
        truncated = True
    if end > total:
        end = total
    if start > total:
        raise FileActionError("bad_request", f"The file has only {total} lines.")
    picked = [{"line": n, "text": lines[n - 1]} for n in range(start, end + 1)]
    return {
        "ok": True, "method": "file.read", "path": str(target), "start_line": start, "end_line": end,
        "total_lines": total, "lines": picked, "truncated": truncated, "sha256": _sha256_bytes(data), "bytes": len(data),
    }


def write_file(path: Any, content: Any, append: bool = False, make_dirs: bool = False) -> dict[str, Any]:
    target = _abs(path)
    text = _clean_content(content)
    if target.exists() and target.is_dir():
        raise FileActionError("is_directory", "That path is a folder.")
    if not target.parent.exists():
        if make_dirs:
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            raise FileActionError("no_parent", "The parent folder does not exist.")
    _check_writable(target)
    if append:
        existing = b""
        if target.exists():
            existing = _read_bytes(target)
            if existing and b"\x00" in existing[:8192]:
                raise FileActionError("binary_file", f"{target.name} looks like a binary file.")
        new_data = existing + text.encode("utf-8")
        if len(new_data) > MAX_WRITE_BYTES:
            raise FileActionError("too_large", f"The result would be larger than {MAX_WRITE_BYTES} bytes.")
        try:
            with open(target, "ab") as handle:
                handle.write(text.encode("utf-8"))
        except OSError as exc:
            raise FileActionError("write_failed", f"Could not write {target.name}: {type(exc).__name__}") from exc
        data = new_data
    else:
        try:
            data = _atomic_write(target, text)
        except OSError as exc:
            raise FileActionError("write_failed", f"Could not write {target.name}: {type(exc).__name__}") from exc
    return {
        "ok": True, "method": "file.write", "path": str(target), "append": bool(append),
        "bytes": len(data), "sha256": _sha256_bytes(data),
    }


def edit_lines(path: Any, start_line: Any, end_line: Any, content: Any) -> dict[str, Any]:
    target = _abs(path)
    data = _read_bytes(target)
    text = _decode_text(data, target.name)
    replacement = _clean_content(content)
    lines = text.splitlines()
    try:
        start = int(start_line)
        end = int(end_line)
    except (TypeError, ValueError) as exc:
        raise FileActionError("bad_request", "Line numbers must be integers.") from exc
    if start < 1 or end < start - 1 or start > len(lines) + 1 or end > len(lines):
        raise FileActionError("bad_request", f"Line range must fit inside 1..{len(lines)} (end may be start-1 to insert).")
    _check_writable(target)
    new_lines = replacement.splitlines() if replacement != "" else []
    merged = lines[:start - 1] + new_lines + lines[end:]
    had_newline = text.endswith(("\n", "\r"))
    new_text = "\n".join(merged) + ("\n" if had_newline and merged else "")
    try:
        new_data = _atomic_write(target, new_text)
    except OSError as exc:
        raise FileActionError("write_failed", f"Could not write {target.name}: {type(exc).__name__}") from exc
    shown_end = min(len(merged), max(start, start + len(new_lines) - 1)) if new_lines else start - 1
    shown = [{"line": n, "text": merged[n - 1]} for n in range(start, shown_end + 1)] if shown_end >= start else []
    return {
        "ok": True, "method": "file.edit", "path": str(target), "start_line": start, "end_line": end,
        "replaced_lines": end - start + 1, "new_total_lines": len(merged), "lines": shown,
        "sha256": _sha256_bytes(new_data), "bytes": len(new_data),
    }


def _dest_path(dest: Any, source: Path) -> Path:
    target = _abs(dest)
    if target.exists() and target.is_dir():
        target = target / source.name
    return target


def copy_path(source: Any, dest: Any, overwrite: bool = False) -> dict[str, Any]:
    src = _abs(source)
    if not src.exists():
        raise FileActionError("not_found", f"Source not found: {src.name}")
    dst = _dest_path(dest, src)
    if dst == src:
        raise FileActionError("bad_request", "Source and destination are the same path.")
    is_dir = src.is_dir()
    if is_dir and src in dst.parents:
        raise FileActionError("bad_request", "A folder cannot be copied into itself.")
    _check_writable(dst)
    if dst.exists():
        if not overwrite:
            raise FileActionError("exists", "The destination already exists. Set overwrite to replace it.")
        if is_dir and dst.is_dir():
            shutil.rmtree(dst)
        elif dst.is_dir() or is_dir:
            raise FileActionError("bad_request", "The destination type does not match the source.")
        else:
            dst.unlink()
    try:
        if is_dir:
            before = sum(1 for _ in src.rglob("*"))
            shutil.copytree(src, dst)
            return {"ok": True, "method": "file.copy", "source": str(src), "dest": str(dst), "directory": True, "entries": before}
        shutil.copy2(src, dst)
        return {"ok": True, "method": "file.copy", "source": str(src), "dest": str(dst), "directory": False, "sha256": sha256_file(dst)}
    except OSError as exc:
        raise FileActionError("copy_failed", f"Could not copy {src.name}: {type(exc).__name__}") from exc


def move_path(source: Any, dest: Any, overwrite: bool = False) -> dict[str, Any]:
    src = _abs(source)
    if not src.exists():
        raise FileActionError("not_found", f"Source not found: {src.name}")
    if _protected(src):
        raise FileActionError("protected_path", "That location is protected and cannot be moved.")
    dst = _dest_path(dest, src)
    if dst == src:
        raise FileActionError("bad_request", "Source and destination are the same path.")
    if src.is_dir() and src in dst.parents:
        raise FileActionError("bad_request", "A folder cannot be moved into itself.")
    _check_writable(dst)
    if dst.exists():
        if not overwrite:
            raise FileActionError("exists", "The destination already exists. Set overwrite to replace it.")
        if dst.is_dir() and not src.is_dir():
            raise FileActionError("bad_request", "The destination is a folder; use a full file path.")
        if src.is_dir() and dst.is_dir():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    is_dir = src.is_dir()
    digest = None if is_dir else sha256_file(src)
    try:
        shutil.move(str(src), str(dst))
    except OSError as exc:
        raise FileActionError("move_failed", f"Could not move {src.name}: {type(exc).__name__}") from exc
    return {"ok": True, "method": "file.move", "source": str(src), "dest": str(dst), "directory": is_dir, **({"sha256": digest} if digest else {})}


def rename_path(path: Any, name: Any) -> dict[str, Any]:
    src = _abs(path)
    if not src.exists():
        raise FileActionError("not_found", f"File not found: {src.name}")
    if _protected(src):
        raise FileActionError("protected_path", "That location is protected and cannot be renamed.")
    if not isinstance(name, str) or not name.strip():
        raise FileActionError("bad_request", "A new name is required.")
    clean = name.strip()
    if len(clean) > 200 or any(ch in clean for ch in ("/", "\\", "\x00")) or clean in (".", ".."):
        raise FileActionError("bad_request", "The new name must be a plain file name without folders.")
    dst = src.parent / clean
    if dst == src:
        raise FileActionError("bad_request", "The new name is the same as the current name.")
    if dst.exists():
        raise FileActionError("exists", f"An item named {clean} already exists.")
    _check_writable(dst)
    is_dir = src.is_dir()
    digest = None if is_dir else sha256_file(src)
    try:
        src.rename(dst)
    except OSError as exc:
        raise FileActionError("rename_failed", f"Could not rename {src.name}: {type(exc).__name__}") from exc
    return {"ok": True, "method": "file.rename", "path": str(dst), "old_path": str(src), "directory": is_dir, **({"sha256": digest} if digest else {})}


def _recycle_windows(path: Path) -> None:
    import ctypes
    import ctypes.wintypes as wt

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
            ("fFlags", wt.WORD), ("fAnyOperationsAborted", wt.BOOL), ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wt.LPCWSTR),
        ]

    FO_DELETE = 3
    FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 0x0004, 0x0010, 0x0040, 0x0400
    buf = ctypes.create_unicode_buffer(str(path) + "\0")
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.cast(buf, wt.LPCWSTR)
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0 or op.fAnyOperationsAborted or path.exists():
        raise FileActionError("recycle_failed", "Windows did not move the item to the Recycle Bin.")


def _recycle_posix(path: Path) -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    trash = base / "Trash"
    files_dir = trash / "files"
    info_dir = trash / "info"
    files_dir.mkdir(parents=True, exist_ok=True)
    info_dir.mkdir(parents=True, exist_ok=True)
    name = path.name
    candidate = name
    counter = 1
    while (files_dir / candidate).exists() or (info_dir / (candidate + ".trashinfo")).exists():
        stem = path.stem
        suffix = path.suffix
        candidate = f"{stem}.{counter}{suffix}"
        counter += 1
    target = files_dir / candidate
    info = info_dir / (candidate + ".trashinfo")
    try:
        shutil.move(str(path), str(target))
        stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        info.write_text(f"[Trash Info]\nPath={urllib.parse.quote(str(path))}\nDeletionDate={stamp}\n", encoding="utf-8")
    except OSError as exc:
        if target.exists() and not path.exists():
            try:
                shutil.move(str(target), str(path))
            except OSError:
                pass
        raise FileActionError("recycle_failed", f"Could not move the item to the trash: {type(exc).__name__}") from exc
    return target


def recycle_path(path: Path) -> Path | None:
    """Send a file or folder to the Recycle Bin. Returns the trash path on Linux."""
    if os.name == "nt":
        _recycle_windows(path)
        return None
    if os.name == "posix":
        return _recycle_posix(path)
    raise FileActionError("unsupported_platform", "Recycle Bin delete runs only on Windows or Linux.")


def delete_path(path: Any, recycle: bool = True) -> dict[str, Any]:
    target = _abs(path)
    if not target.exists():
        raise FileActionError("not_found", f"Item not found: {target.name}")
    if _protected(target):
        raise FileActionError("protected_path", "That location is protected and cannot be deleted.")
    if recycle:
        trash = recycle_path(target)
        if target.exists():
            raise FileActionError("recycle_failed", "The item is still in place after recycling.")
        out: dict[str, Any] = {"ok": True, "method": "file.delete", "path": str(target), "recycled": True, "permanent": False}
        if trash is not None:
            out["trash_path"] = str(trash)
        return out
    try:
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
    except OSError as exc:
        raise FileActionError("delete_failed", f"Could not delete {target.name}: {type(exc).__name__}") from exc
    return {"ok": True, "method": "file.delete", "path": str(target), "recycled": False, "permanent": True}


def list_dir(path: Any, pattern: Any = None) -> dict[str, Any]:
    target = _abs(path)
    if not target.exists():
        raise FileActionError("not_found", f"Folder not found: {target.name}")
    if not target.is_dir():
        raise FileActionError("not_a_dir", f"Not a folder: {target.name}")
    pat = str(pattern or "").strip().lower()
    entries: list[dict[str, Any]] = []
    truncated = False
    try:
        items = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise FileActionError("list_failed", f"Could not list {target.name}: {type(exc).__name__}") from exc
    for item in items:
        if pat and not fnmatch.fnmatch(item.name.lower(), pat):
            continue
        if len(entries) >= MAX_LIST:
            truncated = True
            break
        try:
            st = item.stat()
            kind = "dir" if item.is_dir() else "file"
            entries.append({
                "name": item.name, "type": kind, "size": int(st.st_size) if kind == "file" else None,
                "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%dT%H:%M:%S"),
            })
        except OSError:
            entries.append({"name": item.name, "type": "other", "size": None, "modified": None})
    return {"ok": True, "method": "file.list", "path": str(target), "entries": entries, "truncated": truncated}


def _name_matches(name: str, pattern: str) -> bool:
    low = name.lower()
    pat = pattern.lower()
    if any(ch in pat for ch in "*?["):
        return fnmatch.fnmatch(low, pat)
    return pat in low


def search_files(root: Any, name: Any = None, text: Any = None, max_results: Any = 50) -> dict[str, Any]:
    base = _abs(root)
    if not base.exists():
        raise FileActionError("not_found", f"Folder not found: {base.name}")
    if not base.is_dir():
        raise FileActionError("not_a_dir", f"Not a folder: {base.name}")
    name_q = str(name).strip() if name not in (None, "") else ""
    text_q = str(text) if text not in (None, "") else ""
    if not name_q and not text_q:
        raise FileActionError("bad_request", "Give a file name pattern, text to find, or both.")
    if len(name_q) > 200 or len(text_q) > 200:
        raise FileActionError("bad_request", "Search terms must be 200 characters or less.")
    if "\x00" in name_q + text_q:
        raise FileActionError("bad_request", "Search terms contain a null character.")
    try:
        limit = max(1, min(MAX_SEARCH_RESULTS, int(max_results if max_results not in (None, "") else 50)))
    except (TypeError, ValueError) as exc:
        raise FileActionError("bad_request", "max_results must be an integer.") from exc
    results: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    deadline = time.monotonic() + 20.0
    for current, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for filename in sorted(files):
            if len(results) >= limit or scanned >= MAX_SEARCH_FILES or time.monotonic() > deadline:
                truncated = True
                break
            path = Path(current) / filename
            scanned += 1
            name_ok = _name_matches(filename, name_q) if name_q else True
            if name_q and not text_q:
                if name_ok:
                    results.append({"path": str(path), "kind": "name"})
                continue
            if not name_ok:
                continue
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    if name_q and text_q and name_ok:
                        continue
                    continue
                raw = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue
            content = raw.decode("utf-8", errors="replace")
            needle = text_q.lower()
            for idx, line in enumerate(content.splitlines(), start=1):
                if needle in line.lower():
                    results.append({
                        "path": str(path), "kind": "content", "line": idx,
                        "snippet": line.strip()[:200],
                    })
                    if len(results) >= limit:
                        truncated = True
                        break
        if truncated:
            break
    return {
        "ok": True, "method": "file.search", "root": str(base), "name": name_q, "text": text_q,
        "results": results, "count": len(results), "scanned": scanned, "truncated": truncated,
    }


# ---------- read-back checks ----------

def _check(name: str, ok: bool, detail: str = "") -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail[:240]}


def verify_action(method: str, args: dict[str, Any], evidence: dict[str, Any] | None) -> dict[str, Any]:
    """Independent read-back for every file action."""
    action = method.split(".", 1)[1] if "." in method else method
    checks: list[dict[str, Any]] = []
    try:
        if action == "read":
            again = read_file(args.get("path"), args.get("start_line"), args.get("end_line"))
            checks.append(_check("lines_match", again["lines"] == (evidence or {}).get("lines"), f"{len(again['lines'])} lines"))
        elif action == "write":
            target = _abs(args.get("path"))
            expected = args.get("content")
            data = _read_bytes(target)
            text = data.decode("utf-8", errors="replace")
            if args.get("append"):
                checks.append(_check("appended", text.endswith(str(expected)) and len(data) >= len(str(expected).encode("utf-8"))))
            else:
                checks.append(_check("content_matches", text == expected and _sha256_bytes(data) == (evidence or {}).get("sha256")))
        elif action == "edit":
            target = _abs(args.get("path"))
            data = _read_bytes(target, limit=MAX_WRITE_BYTES + MAX_READ_BYTES)
            ev = evidence or {}
            checks.append(_check("file_hash_matches", _sha256_bytes(data) == ev.get("sha256")))
            lines = ev.get("lines") or []
            if lines:
                again = read_file(args.get("path"), lines[0]["line"], lines[-1]["line"])
                checks.append(_check("edited_lines_match", again["lines"] == lines))
            else:
                checks.append(_check("edited_lines_match", True, "range removed"))
        elif action in ("copy", "move", "rename"):
            ev = evidence or {}
            dst_raw = ev.get("dest") if action != "rename" else ev.get("path")
            dst = _abs(dst_raw)
            checks.append(_check("dest_exists", dst.exists(), dst.name))
            if dst.exists() and not ev.get("directory"):
                checks.append(_check("dest_hash_matches", sha256_file(dst) == ev.get("sha256")))
            if action in ("move", "rename"):
                old = _abs(ev.get("source") if action == "move" else ev.get("old_path"))
                checks.append(_check("source_gone", not old.exists()))
        elif action == "delete":
            target = _abs(args.get("path"))
            checks.append(_check("path_gone", not target.exists(), target.name))
        elif action == "list":
            again = list_dir(args.get("path"), args.get("pattern"))
            a = [(e["name"], e["type"]) for e in again["entries"]]
            b = [(e["name"], e["type"]) for e in (evidence or {}).get("entries", [])]
            checks.append(_check("entries_match", a == b, f"{len(a)} entries"))
        elif action == "search":
            ev = evidence or {}
            root = _abs(args.get("root"))
            checks.append(_check("root_exists", root.is_dir(), root.name))
            results = ev.get("results") or []
            for item in results[:20]:
                p = Path(item.get("path", ""))
                ok = p.exists()
                if ok and item.get("kind") == "content":
                    try:
                        raw = p.read_bytes()[:MAX_SEARCH_FILE_BYTES]
                        lines = raw.decode("utf-8", errors="replace").splitlines()
                        line_no = int(item.get("line") or 0)
                        ok = 1 <= line_no <= len(lines) and str(args.get("text") or "").lower() in lines[line_no - 1].lower()
                    except (OSError, ValueError):
                        ok = False
                checks.append(_check("result_exists", ok, p.name))
            if not results:
                checks.append(_check("query_valid", bool(ev.get("name") or ev.get("text")), "no matches to re-check"))
        else:
            raise FileActionError("unknown_action", f"Cannot verify file action: {action}")
    except FileActionError as exc:
        checks.append(_check("read_back", False, exc.message))
    verified = bool(checks) and all(c["ok"] for c in checks)
    return {"verified": verified, "state": "verified" if verified else "failed", "checks": checks, "method": f"file.{action}"}
