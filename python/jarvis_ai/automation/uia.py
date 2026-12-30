"""A2 UI Automation tree reader for Windows.

Uses the built-in .NET UIAutomationClient through PowerShell, so it needs no
extra Python packages. This gives a structured "no-vision" view of a window
(role, name, value, bounds, usable patterns) and lets JARVIS invoke controls,
answer dialogs and read fields back. Cannot run in the Linux workspace.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
from typing import Any

MAX_TREE_NODES = 500
MAX_SUMMARY_CHARS = 12_000


class UiaError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


_UIA_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]
$TS = [System.Windows.Automation.TreeScope]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$patternMap = @(
  @('invoke', [System.Windows.Automation.InvokePattern]::Pattern),
  @('toggle', [System.Windows.Automation.TogglePattern]::Pattern),
  @('value', [System.Windows.Automation.ValuePattern]::Pattern),
  @('select', [System.Windows.Automation.SelectionItemPattern]::Pattern),
  @('expand', [System.Windows.Automation.ExpandCollapsePattern]::Pattern)
)
function Get-Patterns($el) {
  $list = @()
  foreach ($pair in $patternMap) {
    $obj = $null
    try { if ($el.TryGetCurrentPattern($pair[1], [ref]$obj)) { $list += $pair[0] } } catch {}
  }
  return $list
}
function Get-Info($el, $depth) {
  $r = $el.Current
  $role = ([string]$r.ControlType.ProgrammaticName) -replace '^ControlType\.', ''
  $rect = $r.BoundingRectangle
  $bounds = $null
  try {
    if (-not $rect.IsEmpty -and $rect.Width -gt 0 -and $rect.Height -gt 0) {
      $bounds = @{ x = [int][math]::Round($rect.X); y = [int][math]::Round($rect.Y); width = [int][math]::Round($rect.Width); height = [int][math]::Round($rect.Height) }
    }
  } catch {}
  $val = $null
  try {
    $vp = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) { $val = [string]$vp.Current.Value; if ($val.Length -gt 300) { $val = $val.Substring(0, 300) } }
  } catch {}
  $patterns = Get-Patterns $el
  return [ordered]@{
    role = $role; name = [string]$r.Name; automation_id = [string]$r.AutomationId; class_name = [string]$r.ClassName;
    enabled = [bool]$r.IsEnabled; focused = [bool]$r.HasKeyboardFocus; password = [bool]$r.IsPassword; bounds = $bounds; value = $val;
    patterns = $patterns; depth = $depth
  }
}
function Get-Root($h) {
  if ($h -and [long]$h -ne 0) { return $AE::FromHandle([IntPtr][long]$h) }
  return $AE::FocusedElement
}
function Find-Target($root, $name, $role, $index) {
  $wantedName = ([string]$name).Trim().ToLowerInvariant()
  $wantedRole = ([string]$role).Trim().ToLowerInvariant()
  $all = $root.FindAll($TS::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
  $exact = @(); $partial = @()
  for ($i = 0; $i -lt $all.Count -and $i -lt 3000; $i++) {
    $el = $all.Item($i)
    try {
      $r = $el.Current
      $rn = ([string]$r.Name).Trim().ToLowerInvariant()
      $rr = (([string]$r.ControlType.ProgrammaticName) -replace '^ControlType\.', '').ToLowerInvariant()
      if ($wantedRole -and $rr -ne $wantedRole) { continue }
      if ($wantedName) {
        if ($rn -eq $wantedName) { $exact += $el }
        elseif ($rn.Contains($wantedName)) { $partial += $el }
      } else { $exact += $el }
    } catch {}
  }
  $hits = if ($exact.Count -gt 0) { $exact } else { $partial }
  $idx = [int]$index
  if ($idx -lt 0 -or $idx -ge $hits.Count) { return $null }
  return $hits[$idx]
}
try {
  $p = [Console]::In.ReadToEnd() | ConvertFrom-Json
  $action = [string]$p.action
  $root = Get-Root $p.hwnd
  if ($null -eq $root) { throw 'No foreground window is available.' }
  if ($action -eq 'tree') {
    $maxNodes = [int]$p.max_nodes; if ($maxNodes -lt 1) { $maxNodes = 200 }; if ($maxNodes -gt 500) { $maxNodes = 500 }
    $maxDepth = [int]$p.max_depth; if ($maxDepth -lt 1) { $maxDepth = 6 }; if ($maxDepth -gt 12) { $maxDepth = 12 }
    $filter = ([string]$p.name_contains).Trim().ToLowerInvariant()
    $nodes = @()
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue(@($root, 0))
    while ($queue.Count -gt 0 -and $nodes.Count -lt $maxNodes) {
      $item = $queue.Dequeue(); $el = $item[0]; $depth = [int]$item[1]
      try {
        $info = Get-Info $el $depth
        if (-not $filter -or ([string]$info.name).ToLowerInvariant().Contains($filter)) { $nodes += $info }
        if ($depth -lt $maxDepth) {
          $child = $walker.GetFirstChild($el)
          while ($null -ne $child) {
            $queue.Enqueue(@($child, $depth + 1))
            $child = $walker.GetNextSibling($child)
          }
        }
      } catch {}
    }
    $rootInfo = Get-Info $root 0
    @{ ok = $true; action = 'tree'; root = $rootInfo; nodes = $nodes; count = $nodes.Count } | ConvertTo-Json -Compress -Depth 8
  }
  elseif ($action -eq 'focus' -or $action -eq 'invoke' -or $action -eq 'value' -or $action -eq 'set') {
    $target = Find-Target $root $p.name $p.role $p.index
    if ($null -eq $target) { @{ ok = $true; found = $false } | ConvertTo-Json -Compress -Depth 8; return }
    if ($action -eq 'set') {
      $info = Get-Info $target 0
      if ($info.password) { @{ ok = $true; found = $true; done = 'password_blocked'; info = $info } | ConvertTo-Json -Compress -Depth 8; return }
      $done = 'none'
      $full = $null
      try {
        $pat = $null
        if ($target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$pat)) {
          if ($pat.Current.IsReadOnly) { $done = 'read_only' }
          else { $pat.SetValue([string]$p.text); $done = 'value'; $full = [string]$pat.Current.Value }
        }
      } catch { $done = 'none' }
      $after = Get-Info $target 0
      if ($null -ne $full) { $after.value = $full }
      @{ ok = $true; found = $true; done = $done; info = $after } | ConvertTo-Json -Compress -Depth 8
    }
    elseif ($action -eq 'focus') {
      $target.SetFocus()
      Start-Sleep -Milliseconds 80
      $info = Get-Info $target 0
      @{ ok = $true; found = $true; info = $info } | ConvertTo-Json -Compress -Depth 8
    }
    elseif ($action -eq 'value') {
      $info = Get-Info $target 0
      @{ ok = $true; found = $true; info = $info } | ConvertTo-Json -Compress -Depth 8
    }
    else {
      $done = 'none'
      try {
        $pat = $null
        if ($target.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat)) { $pat.Invoke(); $done = 'invoke' }
        elseif ($target.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pat)) { $pat.Toggle(); $done = 'toggle' }
        elseif ($target.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pat)) { $pat.Select(); $done = 'select' }
        elseif ($target.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pat)) { $pat.Expand(); $done = 'expand' }
      } catch { $done = 'none' }
      $info = Get-Info $target 0
      @{ ok = $true; found = $true; done = $done; info = $info } | ConvertTo-Json -Compress -Depth 8
    }
  }
  else { @{ ok = $false; error = 'Unknown UI Automation action.' } | ConvertTo-Json -Compress }
} catch {
  @{ ok = $false; error = [string]$_.Exception.Message } | ConvertTo-Json -Compress
}
"""


def clean_role(value: Any) -> str:
    role = str(value or "").strip()
    if role.lower().startswith("controltype."):
        role = role.split(".", 1)[1]
    return role


def parse_output(text: str) -> dict[str, Any]:
    for line in reversed([line.strip() for line in str(text or "").splitlines() if line.strip()]):
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise UiaError("uia_failed", "UI Automation did not return a result.")


def format_node(node: dict[str, Any]) -> str:
    depth = max(0, min(12, int(node.get("depth") or 0)))
    role = clean_role(node.get("role")) or "Control"
    name = " ".join(str(node.get("name") or "").split())
    parts = [f"{'  ' * depth}[{role}]"]
    if name:
        parts.append(f'"{name[:80]}"')
    if node.get("automation_id"):
        parts.append(f"id={node.get('automation_id')}")
    value = node.get("value")
    if value not in (None, ""):
        parts.append(f"value={str(value)[:80]!r}")
    if node.get("focused"):
        parts.append("focused")
    if node.get("enabled") is False:
        parts.append("disabled")
    patterns = node.get("patterns") or []
    if patterns:
        parts.append("(" + ",".join(str(p) for p in patterns) + ")")
    bounds = node.get("bounds")
    if isinstance(bounds, dict) and bounds.get("width") and bounds.get("height"):
        parts.append(f"@{bounds.get('x')},{bounds.get('y')} {bounds.get('width')}x{bounds.get('height')}")
    return " ".join(parts)


def summarize_tree(nodes: list[dict[str, Any]], limit: int = MAX_SUMMARY_CHARS) -> str:
    lines = [format_node(n) for n in nodes if isinstance(n, dict)]
    text = "\n".join(lines)
    if len(text) > limit:
        return text[:limit] + "\n... (tree cut)"
    return text


def filter_nodes(nodes: list[dict[str, Any]], name_contains: str | None = None, role: str | None = None) -> list[dict[str, Any]]:
    needle = str(name_contains or "").strip().lower()
    wanted_role = clean_role(role).lower()
    out = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if needle and needle not in str(node.get("name") or "").lower():
            continue
        if wanted_role and clean_role(node.get("role")).lower() != wanted_role:
            continue
        out.append(node)
    return out


class UiaClient:
    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    def _run(self, payload: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            raise UiaError("unsupported_platform", "UI Automation runs only on Windows.")
        encoded = base64.b64encode(_UIA_PS.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                input=json.dumps(payload), capture_output=True, text=True, timeout=self.timeout,
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as exc:
            raise UiaError("uia_unavailable", "PowerShell was not found.") from exc
        except subprocess.TimeoutExpired as exc:
            raise UiaError("timeout", f"UI Automation did not finish in {self.timeout:g} seconds.") from exc
        except (OSError, ValueError) as exc:
            raise UiaError("uia_failed", f"UI Automation could not start: {type(exc).__name__}") from exc
        result = parse_output(proc.stdout or "")
        if not result.get("ok"):
            raise UiaError("uia_failed", str(result.get("error") or "UI Automation reported an error.")[:300])
        return result

    def tree(self, hwnd: int, max_nodes: int = 200, max_depth: int = 6, name_contains: str | None = None) -> dict[str, Any]:
        nodes = max(1, min(MAX_TREE_NODES, int(max_nodes)))
        depth = max(1, min(12, int(max_depth)))
        result = self._run({"action": "tree", "hwnd": hwnd, "max_nodes": nodes, "max_depth": depth, "name_contains": name_contains or ""})
        items = result.get("nodes") or []
        summary = summarize_tree(items)
        return {"ok": True, "method": "desktop.uia_tree", "root": result.get("root") or {}, "nodes": items, "count": len(items), "summary": summary}

    def focus(self, hwnd: int, name: str, role: str | None = None, index: int = 0) -> dict[str, Any]:
        result = self._run({"action": "focus", "hwnd": hwnd, "name": name, "role": clean_role(role), "index": index})
        if not result.get("found"):
            raise UiaError("not_found", f"No control named '{name}' was found in the window.")
        info = result.get("info") or {}
        if not info.get("focused"):
            raise UiaError("focus_failed", "Windows did not move focus to that control.")
        return info

    def read_value(self, hwnd: int, name: str, role: str | None = None, index: int = 0) -> dict[str, Any]:
        result = self._run({"action": "value", "hwnd": hwnd, "name": name, "role": clean_role(role), "index": index})
        if not result.get("found"):
            raise UiaError("not_found", f"No control named '{name}' was found in the window.")
        return result.get("info") or {}

    def invoke(self, hwnd: int, name: str, role: str | None = None, index: int = 0) -> dict[str, Any]:
        result = self._run({"action": "invoke", "hwnd": hwnd, "name": name, "role": clean_role(role), "index": index})
        if not result.get("found"):
            raise UiaError("not_found", f"No control named '{name}' was found in the window.")
        return {"done": str(result.get("done") or "none"), "info": result.get("info") or {}}

    def set_value(self, hwnd: int, name: str, text: str, role: str | None = None, index: int = 0) -> dict[str, Any]:
        """K13: fill a field through the Value pattern in the background, then read the value back."""
        if not isinstance(text, str) or len(text) > 10_000 or "\x00" in text:
            raise UiaError("bad_text", "Text must be up to 10000 characters without a null character.")
        result = self._run({"action": "set", "hwnd": hwnd, "name": name, "role": clean_role(role), "index": index, "text": text})
        if not result.get("found"):
            raise UiaError("not_found", f"No control named '{name}' was found in the window.")
        info = result.get("info") or {}
        done = str(result.get("done") or "none")
        if done == "password_blocked" or info.get("password"):
            raise UiaError("password_blocked", "Password fields are never filled automatically.")
        if done == "read_only":
            raise UiaError("read_only", "The field is read-only.")
        if done != "value":
            raise UiaError("no_value_pattern", "The control does not accept a value through UI Automation.")
        value = info.get("value")
        expected = text.replace("\r\n", "\n")
        if value is None or str(value).replace("\r\n", "\n") != expected:
            raise UiaError("typed_value_mismatch", "The text read back from the field does not match what was sent.")
        return info
