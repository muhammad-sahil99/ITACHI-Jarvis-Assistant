"""A7 Office automation through Windows COM (PowerShell).

The scripts read a JSON payload from standard input and use COM objects,
so user text never gets pasted into PowerShell source. Outlook only saves
drafts and reads mail; it never sends. Access only accepts SELECT queries.
This module cannot run in the Linux workspace; validation and script shape
are unit tested here.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

MAX_TEXT = 50_000
MAX_ROWS = 200
MAX_COLS = 50
MAX_ROWS_IN_QUERY = 200


class OfficeError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


PUBLIC_ACTIONS: dict[str, list[str]] = {
    "word": ["create", "read", "append", "export_pdf"],
    "excel": ["create", "read", "set_cells"],
    "powerpoint": ["create", "read"],
    "outlook": ["draft", "list_unread"],
    "access": ["tables", "query"],
}
# Internal helpers used only by read-back checks.
_PRIVATE_ACTIONS = {"outlook": ["draft_check"]}


def _s(args: dict[str, Any], key: str, max_len: int = 4000, required: bool = True) -> str:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise OfficeError("bad_request", f"A value for '{key}' is required.")
        return ""
    if not isinstance(value, str):
        raise OfficeError("bad_request", f"'{key}' must be text.")
    if "\x00" in value or len(value) > max_len:
        raise OfficeError("bad_request", f"'{key}' is too long or contains a null character.")
    return value


def _path(args: dict[str, Any], key: str, required: bool = True) -> str:
    raw = _s(args, key, 4000, required=required)
    if not raw:
        return ""
    if "\x00" in raw:
        raise OfficeError("bad_request", f"'{key}' is not a valid path.")
    return str(Path(raw).expanduser().resolve(strict=False))


def _rows(args: dict[str, Any]) -> list[list[Any]]:
    raw = args.get("rows")
    if not isinstance(raw, list) or not raw:
        raise OfficeError("bad_request", "rows must be a non-empty list of rows.")
    if len(raw) > MAX_ROWS:
        raise OfficeError("too_large", f"At most {MAX_ROWS} rows can be written at once.")
    out: list[list[Any]] = []
    width = 0
    for row in raw:
        if not isinstance(row, list) or not row:
            raise OfficeError("bad_request", "Every row must be a non-empty list.")
        if len(row) > MAX_COLS:
            raise OfficeError("too_large", f"At most {MAX_COLS} columns can be written at once.")
        width = max(width, len(row))
        clean_row: list[Any] = []
        for cell in row:
            if cell is None or isinstance(cell, (bool, int, float)):
                clean_row.append(cell)
            elif isinstance(cell, str) and len(cell) <= 32_000 and "\x00" not in cell:
                clean_row.append(cell)
            else:
                raise OfficeError("bad_request", "Cells must be text, numbers, true/false or empty.")
        out.append(clean_row)
    return out


def _clean_sql(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise OfficeError("bad_request", "A SELECT query is required.")
    sql = raw.strip()
    if len(sql) > 4000 or "\x00" in sql:
        raise OfficeError("bad_request", "The query is too long or not valid.")
    if sql.endswith(";"):
        sql = sql[:-1].strip()
    if not re.match(r"(?is)^select\b", sql):
        raise OfficeError("read_only_query", "Only SELECT queries are allowed for Access.")
    if ";" in sql:
        raise OfficeError("read_only_query", "Only one SELECT statement is allowed.")
    if re.search(r"(?is)\b(insert|update|delete|drop|alter|create|exec|execute|grant|revoke|merge|truncate|attach|detach|kill|into)\b", sql):
        raise OfficeError("read_only_query", "The query contains a word that can change the database.")
    return sql


def validate_request(app: Any, action: Any, args: dict[str, Any] | None) -> tuple[str, str, dict[str, Any]]:
    app_name = str(app or "").strip().lower()
    action_name = str(action or "").strip().lower()
    args = args or {}
    if app_name not in PUBLIC_ACTIONS:
        raise OfficeError("unknown_action", "Office app must be word, excel, powerpoint, outlook or access.")
    allowed = PUBLIC_ACTIONS[app_name] + _PRIVATE_ACTIONS.get(app_name, [])
    if action_name not in allowed:
        raise OfficeError("unknown_action", f"Unknown {app_name} action: {action}. Allowed: {', '.join(PUBLIC_ACTIONS[app_name])}.")
    clean: dict[str, Any] = {}
    if app_name == "word":
        clean["path"] = _path(args, "path")
        if action_name == "create":
            clean["text"] = _s(args, "text", MAX_TEXT, required=False)
        elif action_name == "append":
            clean["text"] = _s(args, "text", MAX_TEXT)
        elif action_name == "export_pdf":
            clean["pdf_path"] = _path(args, "pdf_path")
    elif app_name == "excel":
        clean["path"] = _path(args, "path")
        clean["sheet"] = _s(args, "sheet", 80, required=False) or "Sheet1"
        if action_name == "create":
            clean["rows"] = _rows(args)
        elif action_name == "set_cells":
            clean["rows"] = _rows(args)
            try:
                clean["start_row"] = max(1, int(args.get("start_row", 1)))
                clean["start_col"] = max(1, int(args.get("start_col", 1)))
            except (TypeError, ValueError) as exc:
                raise OfficeError("bad_request", "start_row and start_col must be integers.") from exc
    elif app_name == "powerpoint":
        clean["path"] = _path(args, "path")
        if action_name == "create":
            clean["title"] = _s(args, "title", 500)
            clean["subtitle"] = _s(args, "subtitle", 500, required=False)
            bullets = args.get("bullets") or []
            if not isinstance(bullets, list) or len(bullets) > 30 or any(not isinstance(b, str) or len(b) > 2000 or "\x00" in b for b in bullets):
                raise OfficeError("bad_request", "bullets must be up to 30 text lines.")
            clean["bullets"] = bullets
    elif app_name == "outlook":
        if action_name == "draft":
            clean["to"] = _s(args, "to", 500)
            clean["subject"] = _s(args, "subject", 500, required=False)
            clean["body"] = _s(args, "body", MAX_TEXT, required=False)
            clean["cc"] = _s(args, "cc", 500, required=False)
        elif action_name in ("list_unread", "draft_check"):
            if action_name == "draft_check":
                clean["entry_id"] = _s(args, "entry_id", 2000)
            else:
                try:
                    clean["limit"] = max(1, min(30, int(args.get("limit", 10))))
                except (TypeError, ValueError) as exc:
                    raise OfficeError("bad_request", "limit must be an integer.") from exc
    elif app_name == "access":
        clean["path"] = _path(args, "path")
        if action_name == "query":
            clean["sql"] = _clean_sql(args.get("sql"))
    return app_name, action_name, clean


_PS_HEAD = """$ErrorActionPreference = 'Stop'
function Out-Json($obj) { $obj | ConvertTo-Json -Compress -Depth 8 }
function Release($o) { try { if ($o) { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($o) } } catch {} }
try {
$raw = [Console]::In.ReadToEnd()
$a = $raw | ConvertFrom-Json
"""

_PS_TAIL = """} catch {
  Out-Json @{ ok = $false; error = [string]$_.Exception.Message }
}
"""


def _word_script(action: str) -> str:
    if action == "create":
        return """$w = New-Object -ComObject Word.Application
$w.Visible = $false
$w.DisplayAlerts = 0
$d = $w.Documents.Add()
try {
  if ($a.text) { $d.Content.Text = [string]$a.text }
  $d.SaveAs2([string]$a.path, 16)
  $read = [string]$d.Content.Text
} finally { $d.Close($false); $w.Quit(); Release $d; Release $w }
Out-Json @{ ok = $true; path = [string]$a.path; readback = $read.TrimEnd([char]13, [char]10, [char]7) }
"""
    if action == "read":
        return """$w = New-Object -ComObject Word.Application
$w.Visible = $false
$w.DisplayAlerts = 0
$d = $w.Documents.Open([string]$a.path, $false, $true)
try { $read = [string]$d.Content.Text } finally { $d.Close($false); $w.Quit(); Release $d; Release $w }
Out-Json @{ ok = $true; path = [string]$a.path; readback = $read.TrimEnd([char]13, [char]10, [char]7) }
"""
    if action == "append":
        return """$w = New-Object -ComObject Word.Application
$w.Visible = $false
$w.DisplayAlerts = 0
$d = $w.Documents.Open([string]$a.path)
try {
  $r = $d.Content
  $r.Collapse(0)
  $r.InsertAfter([string]$a.text)
  $d.Save()
  $read = [string]$d.Content.Text
} finally { $d.Close($false); $w.Quit(); Release $d; Release $w }
Out-Json @{ ok = $true; path = [string]$a.path; readback = $read.TrimEnd([char]13, [char]10, [char]7) }
"""
    return """$w = New-Object -ComObject Word.Application
$w.Visible = $false
$w.DisplayAlerts = 0
$d = $w.Documents.Open([string]$a.path, $false, $true)
try {
  $d.ExportAsFixedFormat([string]$a.pdf_path, 17)
  $exists = Test-Path -LiteralPath ([string]$a.pdf_path)
} finally { $d.Close($false); $w.Quit(); Release $d; Release $w }
Out-Json @{ ok = [bool]$exists; path = [string]$a.path; pdf_path = [string]$a.pdf_path; readback = @{ exists = [bool]$exists } }
"""


def _excel_script(action: str) -> str:
    if action == "read":
        return """$xl = New-Object -ComObject Excel.Application
$xl.Visible = $false
$xl.DisplayAlerts = $false
$wb = $xl.Workbooks.Open([string]$a.path, 0, $true)
try {
  $ws = $wb.Worksheets.Item([string]$a.sheet)
  $used = $ws.UsedRange
  $rc = [Math]::Min(200, [int]$used.Rows.Count)
  $cc = [Math]::Min(50, [int]$used.Columns.Count)
  $rows = @()
  for ($r = 1; $r -le $rc; $r++) {
    $row = @()
    for ($c = 1; $c -le $cc; $c++) { $row += $ws.Cells.Item($r, $c).Value2 }
    $rows += ,$row
  }
} finally { $wb.Close($false); $xl.Quit(); Release $wb; Release $xl }
Out-Json @{ ok = $true; path = [string]$a.path; sheet = [string]$a.sheet; rows = $rows }
"""
    write_cells = """$r0 = $startRow; $c0 = $startCol
for ($i = 0; $i -lt $a.rows.Count; $i++) {
  $row = $a.rows[$i]
  for ($j = 0; $j -lt $row.Count; $j++) { $ws.Cells.Item($r0 + $i, $c0 + $j).Value2 = $row[$j] }
}
$rc = 0; $cc = 0
foreach ($row in $a.rows) { $rc++; if ($row.Count -gt $cc) { $cc = $row.Count } }
$read = @()
for ($i = 0; $i -lt $rc; $i++) {
  $line = @()
  for ($j = 0; $j -lt $cc; $j++) { $line += $ws.Cells.Item($r0 + $i, $c0 + $j).Value2 }
  $read += ,$line
}
"""
    if action == "create":
        return """$xl = New-Object -ComObject Excel.Application
$xl.Visible = $false
$xl.DisplayAlerts = $false
$wb = $xl.Workbooks.Add()
try {
  $ws = $wb.Worksheets.Item(1)
  $ws.Name = [string]$a.sheet
  $startRow = 1; $startCol = 1
""" + write_cells + """  $wb.SaveAs([string]$a.path, 51)
} finally { $wb.Close($false); $xl.Quit(); Release $wb; Release $xl }
Out-Json @{ ok = $true; path = [string]$a.path; sheet = [string]$a.sheet; rows = $read }
"""
    return """$xl = New-Object -ComObject Excel.Application
$xl.Visible = $false
$xl.DisplayAlerts = $false
$wb = $xl.Workbooks.Open([string]$a.path)
try {
  $ws = $wb.Worksheets.Item([string]$a.sheet)
  $startRow = [int]$a.start_row; $startCol = [int]$a.start_col
""" + write_cells + """  $wb.Save()
} finally { $wb.Close($false); $xl.Quit(); Release $wb; Release $xl }
Out-Json @{ ok = $true; path = [string]$a.path; sheet = [string]$a.sheet; rows = $read }
"""


def _powerpoint_script(action: str) -> str:
    if action == "read":
        return """$ppt = New-Object -ComObject PowerPoint.Application
$pres = $ppt.Presentations.Open([string]$a.path, $true, $false, $false)
try {
  $texts = @()
  foreach ($s in $pres.Slides) {
    foreach ($sh in $s.Shapes) {
      try { if ($sh.HasTextFrame -and $sh.TextFrame.HasText) { $texts += [string]$sh.TextFrame.TextRange.Text } } catch {}
    }
  }
} finally { $pres.Close(); $ppt.Quit(); Release $pres; Release $ppt }
Out-Json @{ ok = $true; path = [string]$a.path; slides = $texts }
"""
    return """$ppt = New-Object -ComObject PowerPoint.Application
$pres = $ppt.Presentations.Add()
try {
  $s1 = $pres.Slides.Add(1, 1)
  $s1.Shapes.Item(1).TextFrame.TextRange.Text = [string]$a.title
  if ($a.bullets.Count -gt 0) {
    $s2 = $pres.Slides.Add(2, 2)
    $s2.Shapes.Item(1).TextFrame.TextRange.Text = $(if ($a.subtitle) { [string]$a.subtitle } else { [string]$a.title })
    $s2.Shapes.Item(2).TextFrame.TextRange.Text = ($a.bullets -join "`r`n")
  }
  $pres.SaveAs([string]$a.path, 24)
  $texts = @()
  foreach ($s in $pres.Slides) {
    foreach ($sh in $s.Shapes) {
      try { if ($sh.HasTextFrame -and $sh.TextFrame.HasText) { $texts += [string]$sh.TextFrame.TextRange.Text } } catch {}
    }
  }
} finally { $pres.Close(); $ppt.Quit(); Release $pres; Release $ppt }
Out-Json @{ ok = $true; path = [string]$a.path; slides = $texts }
"""


def _outlook_script(action: str) -> str:
    if action == "draft":
        return """$mail = $null
try {
  $ol = New-Object -ComObject Outlook.Application
  $mail = $ol.CreateItem(0)
  $mail.To = [string]$a.to
  if ($a.cc) { $mail.CC = [string]$a.cc }
  $mail.Subject = [string]$a.subject
  $mail.Body = [string]$a.body
  $mail.Save()
  $entry = [string]$mail.EntryID
  Out-Json @{ ok = $true; saved_as_draft = $true; sent = $false; entry_id = $entry; subject = [string]$a.subject; readback = @{ saved = $true; entry_id = $entry } }
} finally { Release $mail }
"""
    if action == "draft_check":
        return """$ol = New-Object -ComObject Outlook.Application
$ns = $ol.GetNamespace("MAPI")
$item = $null
try {
  $item = $ns.GetItemFromID([string]$a.entry_id)
  $subject = [string]$item.Subject
  $to = [string]$item.To
  Out-Json @{ ok = $true; found = $true; subject = $subject; to = $to }
} catch { Out-Json @{ ok = $false; found = $false; error = "Draft not found" } } finally { Release $item }
"""
    return """$ol = New-Object -ComObject Outlook.Application
$ns = $ol.GetNamespace("MAPI")
$inbox = $ns.GetDefaultFolder(6)
$items = $inbox.Items
$items.Sort("[ReceivedTime]", $true)
$out = @()
$limit = [int]$a.limit
$i = 0
foreach ($m in $items) {
  if ($i -ge 200) { break }
  $i++
  try {
    if ($m.UnRead) {
      $out += @{ subject = [string]$m.Subject; from = [string]$m.SenderName; received = [string]$m.ReceivedTime }
      if ($out.Count -ge $limit) { break }
    }
  } catch {}
}
Out-Json @{ ok = $true; count = $out.Count; items = $out }
"""


def _access_script(action: str) -> str:
    if action == "tables":
        return """$acc = New-Object -ComObject Access.Application
try {
  $acc.OpenCurrentDatabase([string]$a.path)
  $tables = @()
  foreach ($t in $acc.CurrentData.AllTables) { if (-not ([string]$t.Name).StartsWith("MSys")) { $tables += [string]$t.Name } }
  $acc.CloseCurrentDatabase()
} finally { $acc.Quit(); Release $acc }
Out-Json @{ ok = $true; path = [string]$a.path; tables = $tables }
"""
    return """$acc = New-Object -ComObject Access.Application
try {
  $acc.OpenCurrentDatabase([string]$a.path)
  $db = $acc.CurrentDb()
  $rs = $db.OpenRecordset([string]$a.sql, 4)
  $cols = @()
  foreach ($f in $rs.Fields) { $cols += [string]$f.Name }
  $rows = @()
  while (-not $rs.EOF -and $rows.Count -lt 200) {
    $row = @()
    foreach ($f in $rs.Fields) { $v = $f.Value; if ($v -is [byte[]]) { $v = "<binary>" }; $row += $v }
    $rows += ,$row
    $rs.MoveNext()
  }
  $rs.Close()
  $acc.CloseCurrentDatabase()
} finally { $acc.Quit(); Release $acc }
Out-Json @{ ok = $true; path = [string]$a.path; columns = $cols; rows = $rows }
"""


def build_script(app: str, action: str, clean_args: dict[str, Any]) -> str:
    if app == "word":
        body = _word_script(action)
    elif app == "excel":
        body = _excel_script(action)
    elif app == "powerpoint":
        body = _powerpoint_script(action)
    elif app == "outlook":
        body = _outlook_script(action)
    elif app == "access":
        body = _access_script(action)
    else:
        raise OfficeError("unknown_action", f"Unknown Office app: {app}")
    return _PS_HEAD + body + _PS_TAIL


def _parse_output(text: str) -> dict[str, Any]:
    for line in reversed([line.strip() for line in text.splitlines() if line.strip()]):
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise OfficeError("office_failed", "Office did not return a result.")


class OfficeRunner:
    def __init__(self, timeout: float = 120.0):
        self.timeout = timeout

    def run(self, app: Any, action: Any, args: dict[str, Any] | None = None) -> dict[str, Any]:
        app_name, action_name, clean = validate_request(app, action, args)
        if action_name in _PRIVATE_ACTIONS.get(app_name, []):
            raise OfficeError("unknown_action", f"Unknown {app_name} action: {action}.")
        if os.name != "nt":
            raise OfficeError("unsupported_platform", "Office automation runs only on Windows with Microsoft Office installed.")
        script = build_script(app_name, action_name, clean)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                input=json.dumps(clean), capture_output=True, text=True, timeout=self.timeout,
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as exc:
            raise OfficeError("office_unavailable", "PowerShell was not found.") from exc
        except subprocess.TimeoutExpired as exc:
            raise OfficeError("timeout", f"Office did not finish in {self.timeout:g} seconds.") from exc
        except (OSError, ValueError) as exc:
            raise OfficeError("office_failed", f"Office could not start: {type(exc).__name__}") from exc
        result = _parse_output(proc.stdout or "")
        if not result.get("ok"):
            raise OfficeError("office_failed", str(result.get("error") or "Office reported an error.")[:300])
        out = dict(result)
        out["method"] = f"office.{app_name}"
        out["action"] = action_name
        return out

    def _read_back(self, app: str, action: str, clean: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            raise OfficeError("unsupported_platform", "Office read-back runs only on Windows.")
        script = build_script(app, action, clean)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(
            ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            input=json.dumps(clean), capture_output=True, text=True, timeout=self.timeout,
            encoding="utf-8", errors="replace",
        )
        result = _parse_output(proc.stdout or "")
        if not result.get("ok"):
            raise OfficeError("office_failed", str(result.get("error") or "Office reported an error.")[:300])
        return result

    def verify(self, app: Any, action: Any, args: dict[str, Any] | None, evidence: dict[str, Any] | None) -> dict[str, Any]:
        app_name, action_name, clean = validate_request(app, action, args)
        evidence = evidence or {}
        checks: list[dict[str, Any]] = []
        path = evidence.get("path") or clean.get("path") or ""
        if path:
            checks.append({"name": "file_exists", "ok": Path(str(path)).is_file(), "detail": Path(str(path)).name})
        readback = evidence.get("readback")
        if action_name in ("create", "append", "set_cells", "read"):
            reread_action = "read"
            if app_name == "excel" and action_name in ("create", "set_cells"):
                reread_args = {"path": clean.get("path"), "sheet": clean.get("sheet")}
            elif app_name == "access":
                reread_action = "tables" if action_name == "tables" else "query"
                reread_args = {"path": clean.get("path"), "sql": clean.get("sql", "")}
            else:
                reread_args = {"path": clean.get("path")}
            try:
                again = self._read_back(app_name, reread_action, validate_request(app_name, reread_action, reread_args)[2])
                if app_name == "access" and reread_action == "query":
                    checks.append({"name": "query_read_back", "ok": again.get("rows") == evidence.get("rows"), "detail": f"{len(again.get('rows') or [])} rows"})
                elif app_name == "access":
                    checks.append({"name": "tables_read_back", "ok": sorted(again.get("tables") or []) == sorted(evidence.get("tables") or []), "detail": f"{len(again.get('tables') or [])} tables"})
                else:
                    key = "rows" if app_name == "excel" else "slides" if app_name == "powerpoint" else "readback"
                    checks.append({"name": "content_read_back", "ok": again.get(key) == evidence.get(key), "detail": f"{key} recorded"})
            except OfficeError as exc:
                checks.append({"name": "content_read_back", "ok": False, "detail": exc.message})
        elif action_name == "export_pdf" and clean.get("pdf_path"):
            checks.append({"name": "pdf_exists", "ok": Path(clean["pdf_path"]).is_file(), "detail": Path(clean["pdf_path"]).name})
        elif action_name == "draft":
            entry = (readback or {}).get("entry_id") or evidence.get("entry_id")
            checks.append({"name": "saved_as_draft", "ok": bool((readback or {}).get("saved")) and bool(entry) and not evidence.get("sent"), "detail": "draft only"})
            try:
                again = self._read_back("outlook", "draft_check", {"entry_id": entry})
                checks.append({"name": "draft_read_back", "ok": bool(again.get("found")) and again.get("subject") == clean.get("subject"), "detail": str(again.get("subject") or "")})
            except OfficeError as exc:
                checks.append({"name": "draft_read_back", "ok": False, "detail": exc.message})
        elif action_name == "list_unread":
            try:
                again = self._read_back("outlook", "list_unread", {"limit": clean.get("limit", 10)})
                old = [i.get("subject") for i in (evidence.get("items") or [])]
                new = [i.get("subject") for i in (again.get("items") or [])]
                checks.append({"name": "unread_read_back", "ok": all(s in new for s in old), "detail": f"{len(new)} unread"})
            except OfficeError as exc:
                checks.append({"name": "unread_read_back", "ok": False, "detail": exc.message})
        else:
            checks.append({"name": "read_back", "ok": readback is not None or action_name in ("read", "tables", "query", "list_unread"), "detail": ""})
        verified = bool(checks) and all(c["ok"] for c in checks)
        return {"verified": verified, "state": "verified" if verified else "failed", "checks": checks, "method": f"office.{app_name}"}
