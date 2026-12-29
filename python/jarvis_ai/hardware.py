"""I1/I2: hardware monitor and rule-based alerts. Standard library only.

Resource readings use /proc and /sys on Linux and Win32 ctypes calls on Windows.
Sensor readings (temperature, fan, voltage, GPU) come only from real sources:
Linux hwmon and thermal zones, nvidia-smi for NVIDIA GPUs, and LibreHardwareMonitor's
WMI namespace (or the ACPI thermal zone class) when they exist on Windows. When a
source is missing the snapshot says so; it never invents a reading.
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HWMON_ROOT = "/sys/class/hwmon"
THERMAL_ROOT = "/sys/class/thermal"
DMI_ROOT = "/sys/class/dmi/id"
NVIDIA_QUERY = ("name", "temperature.gpu", "utilization.gpu", "memory.used", "memory.total")

# key -> (warn, critical or None). "high" rules alert at or above the limit; fan_rpm alerts at or below.
DEFAULT_RULES: dict[str, list[float | None]] = {
    "cpu_percent": [90.0, 98.0],
    "memory_percent": [88.0, 95.0],
    "disk_percent": [90.0, 96.0],
    "temperature_c": [80.0, 90.0],
    "gpu_temperature_c": [80.0, 90.0],
    "fan_rpm": [300.0, None],
}
LOW_RULES = {"fan_rpm"}
DEFAULT_COOLDOWN_S = 300
MAX_DISKS = 12


class HardwareError(ValueError):
    """A hardware request, rule or setting is not valid."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None


def _number(value: Any) -> float | None:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


# ---------- pure parsers (so tests can use fixed input) ----------


def parse_proc_stat(text: str) -> tuple[float, float] | None:
    """Return (idle_ticks, total_ticks) from the first line of /proc/stat."""
    for line in (text or "").splitlines():
        if not line.startswith("cpu "):
            continue
        parts = line.split()[1:]
        try:
            values = [int(v) for v in parts[:8]]
        except ValueError:
            return None
        if len(values) < 4:
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)  # idle + iowait
        total = sum(values[:8])
        return float(idle), float(total)
    return None


def cpu_percent_from_ticks(prev: tuple[float, float] | None, cur: tuple[float, float] | None) -> float | None:
    """CPU load between two tick samples (idle, total). First sample = load since boot."""
    if cur is None:
        return None
    idle, total = cur
    if prev is not None:
        idle -= prev[0]
        total -= prev[1]
    if total <= 0:
        return None
    percent = max(0.0, min(100.0, (total - max(0.0, idle)) / total * 100.0))
    return round(percent, 1)


def parse_meminfo(text: str) -> dict[str, float] | None:
    """Return total/available/used in bytes from /proc/meminfo."""
    values: dict[str, int] = {}
    for line in (text or "").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if len(parts) < 1:
            continue
        try:
            values[name.strip()] = int(parts[0]) * 1024  # kB to bytes
        except ValueError:
            continue
    total = values.get("MemTotal")
    if not total or total <= 0:
        return None
    available = values.get("MemAvailable", values.get("MemFree", 0))
    used = max(0, total - available)
    return {"total_bytes": float(total), "available_bytes": float(available), "used_bytes": float(used)}


def parse_dmi(root: Path) -> dict[str, str]:
    fields = {"board_vendor": "vendor", "board_name": "board", "bios_version": "bios", "product_name": "product", "sys_vendor": "system_vendor"}
    out: dict[str, str] = {}
    for file_name, key in fields.items():
        text = _read_text(root / file_name)
        if text:
            out[key] = " ".join(text.split())[:120]
    return out


def read_hwmon(root: Path | str = HWMON_ROOT) -> dict[str, Any]:
    """Read Linux /sys/class/hwmon: temp*_input (mC), fan*_input (RPM), in*_input (mV)."""
    out: dict[str, Any] = {"temperatures": [], "fans": [], "voltages": [], "sources": []}
    base = Path(root)
    if not base.is_dir():
        return out
    try:
        dirs = sorted(p for p in base.iterdir() if p.is_dir())
    except OSError:
        return out
    for folder in dirs:
        name = _read_text(folder / "name") or folder.name
        source = f"hwmon:{name}"
        found = False
        for path in sorted(folder.glob("temp*_input")):
            value = _number(_read_text(path))
            if value is None:
                continue
            celsius = value / 1000.0
            if not (-50.0 <= celsius <= 200.0):
                continue
            label = _read_text(path.with_name(path.name.replace("_input", "_label"))) or path.name.replace("_input", "")
            out["temperatures"].append({"source": source, "label": label, "celsius": _round(celsius)})
            found = True
        for path in sorted(folder.glob("fan*_input")):
            value = _number(_read_text(path))
            if value is None or value < 0 or value > 100000:
                continue
            label = _read_text(path.with_name(path.name.replace("_input", "_label"))) or path.name.replace("_input", "")
            out["fans"].append({"source": source, "label": label, "rpm": int(round(value))})
            found = True
        for path in sorted(folder.glob("in*_input")):
            value = _number(_read_text(path))
            if value is None or not (0 <= value <= 30000):
                continue
            label = _read_text(path.with_name(path.name.replace("_input", "_label"))) or path.name.replace("_input", "")
            out["voltages"].append({"source": source, "label": label, "volts": _round(value / 1000.0, 3)})
            found = True
        if found and source not in out["sources"]:
            out["sources"].append(source)
    return out


def read_thermal_zones(root: Path | str = THERMAL_ROOT) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    base = Path(root)
    if not base.is_dir():
        return out
    try:
        zones = sorted(p for p in base.glob("thermal_zone*") if p.is_dir())
    except OSError:
        return out
    for zone in zones:
        kind = _read_text(zone / "type") or zone.name
        value = _number(_read_text(zone / "temp"))
        if value is None:
            continue
        celsius = value / 1000.0
        if -50.0 <= celsius <= 200.0:
            out.append({"source": "thermal_zone", "label": kind, "celsius": _round(celsius)})
    return out


def parse_nvidia_smi(output: str) -> list[dict[str, Any]]:
    """Parse `nvidia-smi --query-gpu=... --format=csv,noheader,nounits` lines."""
    gpus: list[dict[str, Any]] = []
    for line in (output or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5 or not parts[0]:
            continue
        celsius = _number(parts[1])
        util = _number(parts[2])
        used = _number(parts[3])
        total = _number(parts[4])
        if celsius is None:
            continue
        gpus.append({
            "source": "nvidia-smi", "label": parts[0][:80], "celsius": _round(celsius, 0),
            "utilization_percent": _round(util), "memory_used_mb": _round(used, 0),
            "memory_total_mb": _round(total, 0),
        })
    return gpus


def parse_lhm_json(text: str) -> dict[str, list[dict[str, Any]]]:
    """Parse LibreHardwareMonitor WMI sensors (SensorType: Temperature, Fan, Voltage)."""
    out: dict[str, list[dict[str, Any]]] = {"temperatures": [], "fans": [], "voltages": []}
    raw = (text or "").strip()
    if not raw:
        return out
    try:
        data = json.loads(raw)
    except ValueError:
        return out
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("SensorType") or item.get("sensorType") or "").strip().lower()
        name = str(item.get("Name") or item.get("name") or "").strip()[:80] or "sensor"
        value = _number(item.get("Value") if "Value" in item else item.get("value"))
        if value is None:
            continue
        if kind == "temperature" and -50.0 <= value <= 200.0:
            out["temperatures"].append({"source": "LibreHardwareMonitor", "label": name, "celsius": _round(value)})
        elif kind == "fan" and 0 <= value <= 100000:
            out["fans"].append({"source": "LibreHardwareMonitor", "label": name, "rpm": int(round(value))})
        elif kind == "voltage" and 0 <= value <= 30:
            out["voltages"].append({"source": "LibreHardwareMonitor", "label": name, "volts": _round(value, 3)})
    return out


def parse_acpi_thermal(text: str) -> list[dict[str, Any]]:
    """Parse MSAcpi_ThermalZoneTemperature values (tenths of Kelvin) from JSON."""
    out: list[dict[str, Any]] = []
    raw = (text or "").strip()
    if not raw:
        return out
    try:
        data = json.loads(raw)
    except ValueError:
        return out
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("InstanceName") or "ACPI thermal zone")[:80]
        value = _number(item.get("CurrentTemperature"))
        if value is None:
            continue
        celsius = value / 10.0 - 273.15
        if -50.0 <= celsius <= 200.0:
            out.append({"source": "ACPI", "label": name, "celsius": _round(celsius)})
    return out


# ---------- real readers ----------


def _run_quiet(args: list[str], timeout: float = 5.0) -> str | None:
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout


def _windows_cpu_times() -> tuple[float, float] | None:
    class FileTime(ctypes.Structure):
        _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]

    idle, kernel, user = FileTime(), FileTime(), FileTime()
    try:
        ok = ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    if not ok:
        return None

    def value(ft: "FileTime") -> float:
        return float((ft.high << 32) | ft.low)

    i, k, u = value(idle), value(kernel), value(user)
    # GetSystemTimes counts idle inside kernel time, so total = kernel + user.
    return i, k + u


def _windows_memory() -> dict[str, float] | None:
    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
            ("total_phys", ctypes.c_uint64), ("avail_phys", ctypes.c_uint64),
            ("total_page", ctypes.c_uint64), ("avail_page", ctypes.c_uint64),
            ("total_virtual", ctypes.c_uint64), ("avail_virtual", ctypes.c_uint64),
            ("avail_extended", ctypes.c_uint64),
        ]

    status = MemoryStatus()
    status.length = ctypes.sizeof(MemoryStatus)
    try:
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    if not ok or status.total_phys <= 0:
        return None
    return {"total_bytes": float(status.total_phys), "available_bytes": float(status.avail_phys), "used_bytes": float(status.total_phys - status.avail_phys)}


def _windows_disks() -> list[dict[str, Any]]:
    disks: list[dict[str, Any]] = []
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return disks
    for index in range(26):
        if not (mask & (1 << index)):
            continue
        mount = f"{chr(65 + index)}:\\"
        try:
            usage = shutil.disk_usage(mount)
        except OSError:
            continue
        disks.append({
            "mount": mount, "total_gb": _round(usage.total / 1e9, 1), "free_gb": _round(usage.free / 1e9, 1),
            "used_percent": _round((usage.total - usage.free) / usage.total * 100.0 if usage.total else 0.0),
        })
        if len(disks) >= MAX_DISKS:
            break
    return disks


def _windows_uptime() -> float | None:
    try:
        return ctypes.windll.kernel32.GetTickCount64() / 1000.0  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None


def _windows_processes() -> int | None:
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    TH32CS_SNAPPROCESS = 0x00000002

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_uint32), ("usage", ctypes.c_uint32), ("pid", ctypes.c_uint32),
            ("heap", ctypes.c_size_t), ("module", ctypes.c_uint32), ("threads", ctypes.c_uint32),
            ("parent", ctypes.c_uint32), ("priority", ctypes.c_long), ("flags", ctypes.c_uint32),
            ("exe", ctypes.c_wchar * 260),
        ]

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == -1:
        return None
    count = 0
    try:
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(ProcessEntry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            count += 1
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return count


def _windows_motherboard() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\BIOS") as key:
            fields = {"BaseBoardManufacturer": "vendor", "BaseBoardProduct": "board", "BIOSVersion": "bios", "SystemManufacturer": "system_vendor", "SystemProductName": "product"}
            for reg_name, name in fields.items():
                try:
                    value, _ = winreg.QueryValueEx(key, reg_name)
                    text = " ".join(str(value).split())[:120]
                    if text:
                        out[name] = text
                except OSError:
                    continue
    except (ImportError, OSError):
        return out
    return out


def _windows_lhm() -> dict[str, list[dict[str, Any]]]:
    """LibreHardwareMonitor exposes its sensors in root/LibreHardwareMonitor when it runs."""
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$s = Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor "
        "-Property Name,SensorType,Value;"
        "if ($s) { $s | Select-Object Name,SensorType,Value | ConvertTo-Json -Compress }"
    )
    text = _run_quiet(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=8.0)
    return parse_lhm_json(text or "")


def _windows_acpi_thermal() -> list[dict[str, Any]]:
    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$s = Get-CimInstance -Namespace root/WMI -ClassName MSAcpi_ThermalZoneTemperature "
        "-Property InstanceName,CurrentTemperature;"
        "if ($s) { $s | Select-Object InstanceName,CurrentTemperature | ConvertTo-Json -Compress }"
    )
    return parse_acpi_thermal(_run_quiet(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=8.0) or "")


class HardwareReader:
    """Reads real resource and sensor data for the current machine."""

    def __init__(self, hwmon_root: Path | str = HWMON_ROOT, thermal_root: Path | str = THERMAL_ROOT, dmi_root: Path | str = DMI_ROOT,
                 proc_root: Path | str = "/proc", platform_name: str | None = None):
        self.hwmon_root = Path(hwmon_root)
        self.thermal_root = Path(thermal_root)
        self.dmi_root = Path(dmi_root)
        self.proc_root = Path(proc_root)
        self.platform_name = platform_name or sys.platform
        self._prev_ticks: tuple[float, float] | None = None
        self._cpu_model = ""

    @property
    def windows(self) -> bool:
        return self.platform_name.startswith("win")

    def _cpu_ticks(self) -> tuple[float, float] | None:
        if self.windows:
            return _windows_cpu_times()
        return parse_proc_stat(_read_text(self.proc_root / "stat") or "")

    def _cpu_model_name(self) -> str:
        if self._cpu_model:
            return self._cpu_model
        name = ""
        if self.windows:
            name = platform.processor() or ""
        else:
            text = _read_text(self.proc_root / "cpuinfo") or ""
            for line in text.splitlines():
                if line.lower().startswith("model name"):
                    name = line.partition(":")[2].strip()
                    break
            if not name:
                name = platform.processor() or ""
        self._cpu_model = " ".join(name.split())[:120]
        return self._cpu_model

    def resources(self) -> dict[str, Any]:
        ticks = self._cpu_ticks()
        cpu_percent = cpu_percent_from_ticks(self._prev_ticks, ticks)
        if ticks is not None:
            self._prev_ticks = ticks
        memory = _windows_memory() if self.windows else parse_meminfo(_read_text(self.proc_root / "meminfo") or "")
        disks: list[dict[str, Any]] = []
        if self.windows:
            disks = _windows_disks()
        else:
            try:
                usage = shutil.disk_usage("/")
                disks.append({
                    "mount": "/", "total_gb": _round(usage.total / 1e9, 1), "free_gb": _round(usage.free / 1e9, 1),
                    "used_percent": _round((usage.total - usage.free) / usage.total * 100.0 if usage.total else 0.0),
                })
            except OSError:
                disks = []
        uptime: float | None
        processes: int | None
        if self.windows:
            uptime = _windows_uptime()
            processes = _windows_processes()
        else:
            uptime_text = _read_text(self.proc_root / "uptime")
            uptime = _number(uptime_text.split()[0]) if uptime_text else None
            try:
                processes = sum(1 for p in self.proc_root.iterdir() if p.name.isdigit())
            except OSError:
                processes = None
        mem_out: dict[str, Any] = {"total_gb": None, "used_gb": None, "available_gb": None, "percent": None}
        if memory and memory["total_bytes"] > 0:
            total = memory["total_bytes"]
            used = memory["used_bytes"]
            mem_out = {
                "total_gb": _round(total / 1e9, 1), "used_gb": _round(used / 1e9, 1),
                "available_gb": _round(memory["available_bytes"] / 1e9, 1), "percent": _round(used / total * 100.0),
            }
        try:
            cpu_count = os.cpu_count()
        except Exception:
            cpu_count = None
        return {
            "cpu_percent": cpu_percent, "cpu_count": cpu_count, "cpu_model": self._cpu_model_name(),
            "memory": mem_out, "disks": disks,
            "uptime_s": _round(uptime, 0) if uptime is not None else None,
            "processes": processes,
        }

    def sensors(self) -> dict[str, Any]:
        temperatures: list[dict[str, Any]] = []
        fans: list[dict[str, Any]] = []
        voltages: list[dict[str, Any]] = []
        gpus: list[dict[str, Any]] = []
        sources: list[str] = []
        notes: list[str] = []
        if self.windows:
            lhm = _windows_lhm()
            temperatures += lhm["temperatures"]
            fans += lhm["fans"]
            voltages += lhm["voltages"]
            if lhm["temperatures"] or lhm["fans"] or lhm["voltages"]:
                sources.append("LibreHardwareMonitor")
            if not lhm["temperatures"]:
                acpi = _windows_acpi_thermal()
                if acpi:
                    temperatures += acpi
                    sources.append("ACPI")
            if not (lhm["temperatures"] or lhm["fans"] or lhm["voltages"]):
                notes.append("No temperature, fan or voltage source answered. LibreHardwareMonitor (WMI) and the ACPI thermal class are the only sources this build reads on Windows.")
        else:
            hw = read_hwmon(self.hwmon_root)
            temperatures += hw["temperatures"]
            fans += hw["fans"]
            voltages += hw["voltages"]
            sources += hw["sources"]
            zones = read_thermal_zones(self.thermal_root)
            if zones:
                temperatures += zones
                sources.append("thermal_zone")
        nvidia = shutil.which("nvidia-smi")
        if nvidia:
            query = ",".join(NVIDIA_QUERY)
            output = _run_quiet([nvidia, f"--query-gpu={query}", "--format=csv,noheader,nounits"], timeout=5.0)
            if output:
                parsed = parse_nvidia_smi(output)
                if parsed:
                    gpus += parsed
                    sources.append("nvidia-smi")
        if not temperatures:
            notes.append("No temperature sensor was found (hwmon, thermal zones, nvidia-smi, LibreHardwareMonitor).")
        if not fans:
            notes.append("No fan (RPM) sensor was found.")
        if not voltages:
            notes.append("No voltage sensor was found.")
        if not gpus:
            notes.append("No NVIDIA GPU reading was found.")
        return {
            "temperatures": temperatures, "fans": fans, "voltages": voltages, "gpus": gpus,
            "sources": sorted(set(sources)), "notes": notes,
            "available": {
                "temperatures": bool(temperatures), "fans": bool(fans), "voltages": bool(voltages), "gpus": bool(gpus),
            },
            "partial": not (temperatures and fans and voltages and gpus),
        }

    def motherboard(self) -> dict[str, str]:
        if self.windows:
            return _windows_motherboard()
        return parse_dmi(self.dmi_root)

    def snapshot(self) -> dict[str, Any]:
        resources = self.resources()
        sensors = self.sensors()
        return {
            "ok": True,
            "platform": self.platform_name,
            "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "resources": resources,
            "sensors": sensors,
            "motherboard": self.motherboard(),
        }


# ---------- I2: rule-based alerts ----------


def default_rules_config() -> dict[str, Any]:
    return {
        "version": 1,
        "enabled": True,
        "cooldown_s": DEFAULT_COOLDOWN_S,
        "rules": {key: {"warn": limits[0], "critical": limits[1]} for key, limits in DEFAULT_RULES.items()},
    }


def _validate_rules_config(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise HardwareError("rules must be an object.")
    out = default_rules_config()
    if "enabled" in config:
        if not isinstance(config["enabled"], bool):
            raise HardwareError("enabled must be true or false.")
        out["enabled"] = config["enabled"]
    if "cooldown_s" in config:
        value = _number(config["cooldown_s"])
        if value is None or value < 0 or value > 86400:
            raise HardwareError("cooldown_s must be a number from 0 to 86400.")
        out["cooldown_s"] = int(value)
    rules = config.get("rules")
    if rules is not None:
        if not isinstance(rules, dict):
            raise HardwareError("rules must be an object of rule -> {warn, critical}.")
        for key, limits in rules.items():
            if key not in DEFAULT_RULES:
                raise HardwareError(f"Unknown rule '{key}'. Known rules: " + ", ".join(DEFAULT_RULES) + ".")
            if not isinstance(limits, dict):
                raise HardwareError(f"Rule '{key}' must be an object with warn and critical.")
            unknown = [str(k) for k in limits if k not in ("warn", "critical")]
            if unknown:
                raise HardwareError(f"Rule '{key}' has unknown field(s): " + ", ".join(sorted(unknown)) + ".")
            warn = _number(limits.get("warn"))
            if warn is None or warn <= 0:
                raise HardwareError(f"Rule '{key}' needs a positive warn value.")
            critical: float | None = None
            # critical: null turns the critical level off for that rule (warning only).
            if limits.get("critical") is not None:
                critical = _number(limits.get("critical"))
                if critical is None or critical <= 0:
                    raise HardwareError(f"Rule '{key}' critical must be positive.")
                if critical < warn:
                    raise HardwareError(f"Rule '{key}': critical must be at least warn.")
            out["rules"][key] = {"warn": warn, "critical": critical}
    return out


def _metrics(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten one snapshot into metric readings with a subject name."""
    out: list[dict[str, Any]] = []
    resources = snapshot.get("resources") or {}
    sensors = snapshot.get("sensors") or {}
    cpu = _number(resources.get("cpu_percent"))
    if cpu is not None:
        out.append({"key": "cpu_percent", "value": cpu, "subject": "CPU load", "unit": "%"})
    memory = resources.get("memory") or {}
    mem = _number(memory.get("percent"))
    if mem is not None:
        out.append({"key": "memory_percent", "value": mem, "subject": "Memory use", "unit": "%"})
    for disk in resources.get("disks") or []:
        if not isinstance(disk, dict):
            continue
        used = _number(disk.get("used_percent"))
        if used is not None:
            out.append({"key": "disk_percent", "value": used, "subject": "Disk " + str(disk.get("mount") or "?") + " use", "unit": "%"})
    temps = [t for t in sensors.get("temperatures") or [] if isinstance(t, dict) and _number(t.get("celsius")) is not None]
    if temps:
        hottest = max(temps, key=lambda t: _number(t.get("celsius")) or 0.0)
        out.append({"key": "temperature_c", "value": float(_number(hottest.get("celsius")) or 0.0), "subject": f"{hottest.get('label') or 'Sensor'} ({hottest.get('source') or 'sensor'})", "unit": " °C"})
    gpus = [g for g in sensors.get("gpus") or [] if isinstance(g, dict) and _number(g.get("celsius")) is not None]
    if gpus:
        hottest_gpu = max(gpus, key=lambda g: _number(g.get("celsius")) or 0.0)
        out.append({"key": "gpu_temperature_c", "value": float(_number(hottest_gpu.get("celsius")) or 0.0), "subject": str(hottest_gpu.get("label") or "GPU"), "unit": " °C"})
    fans = [f for f in sensors.get("fans") or [] if isinstance(f, dict) and _number(f.get("rpm")) is not None]
    if fans:
        slowest = min(fans, key=lambda f: _number(f.get("rpm")) or 0.0)
        out.append({"key": "fan_rpm", "value": float(_number(slowest.get("rpm")) or 0.0), "subject": f"Fan {slowest.get('label') or '?'} ({slowest.get('source') or 'sensor'})", "unit": " RPM"})
    return out


class HardwareAlertEngine:
    """Rule alerts with persistence, active-alert dedup and a cooldown for repeats."""

    def __init__(self, home: Path | str, clock: Callable[[], float] = time.time):
        self.home = Path(home)
        self.path = self.home / "hardware_rules.json"
        self.clock = clock
        self._active: dict[str, dict[str, Any]] = {}
        self._last_emitted: dict[str, float] = {}
        self.config = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return default_rules_config()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default_rules_config()
        try:
            return _validate_rules_config(raw)
        except HardwareError:
            return default_rules_config()

    def set_config(self, patch: Any) -> dict[str, Any]:
        """Merge a patch into the saved rules; bad input changes nothing."""
        if not isinstance(patch, dict):
            raise HardwareError("rules must be an object.")
        merged = dict(self.config)
        for key in ("enabled", "cooldown_s"):
            if key in patch:
                merged[key] = patch[key]
        if "rules" in patch:
            if not isinstance(patch["rules"], dict):
                raise HardwareError("rules must be an object of rule -> {warn, critical}.")
            current = {k: dict(v) for k, v in self.config["rules"].items()}
            for rule_key, limits in patch["rules"].items():
                if not isinstance(limits, dict):
                    raise HardwareError(f"Rule '{rule_key}' must be an object with warn and critical.")
                entry = dict(current.get(rule_key, {}))
                if "warn" in limits:
                    entry["warn"] = limits["warn"]
                if "critical" in limits:
                    entry["critical"] = limits["critical"]
                current[rule_key] = entry
            merged["rules"] = current
        clean = _validate_rules_config(merged)
        self.config = clean
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="hardware-rules-", suffix=".json", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(clean, handle, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return dict(clean)

    def evaluate(self, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        """All alerts for this snapshot, sorted by severity. No side effects."""
        if not self.config.get("enabled", True):
            return []
        now = self.clock()
        out: list[dict[str, Any]] = []
        for reading in _metrics(snapshot):
            rule = self.config["rules"].get(reading["key"])
            if not rule:
                continue
            warn = _number(rule.get("warn"))
            critical = _number(rule.get("critical"))
            if warn is None:
                continue
            value = reading["value"]
            low = reading["key"] in LOW_RULES
            severity = ""
            threshold: float | None = None
            if low:
                if critical is not None and value <= critical:
                    severity, threshold = "critical", critical
                elif value <= warn:
                    severity, threshold = "warning", warn
            else:
                if critical is not None and value >= critical:
                    severity, threshold = "critical", critical
                elif value >= warn:
                    severity, threshold = "warning", warn
            if not severity or threshold is None:
                continue
            direction = "or lower" if low else "or higher"
            out.append({
                "id": f"{reading['key']}|{reading['subject']}",
                "key": reading["key"], "severity": severity, "subject": reading["subject"],
                "value": _round(value), "threshold": threshold, "unit": reading["unit"],
                "message": f"{reading['subject']} is {_round(value)}{reading['unit']} ({severity} limit {threshold}{direction}).",
                "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
            })
        rank = {"critical": 0, "warning": 1}
        out.sort(key=lambda a: (rank.get(a["severity"], 2), a["id"]))
        return out

    def poll(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Evaluate and return new, cleared and active alerts. Repeats wait for the cooldown."""
        alerts = self.evaluate(snapshot)
        by_id = {a["id"]: a for a in alerts}
        rank = {"warning": 1, "critical": 2}
        now = self.clock()
        new: list[dict[str, Any]] = []
        for alert in alerts:
            previous = self._active.get(alert["id"])
            escalated = previous is not None and rank.get(alert["severity"], 0) > rank.get(previous["severity"], 0)
            cooled = now - self._last_emitted.get(alert["id"], -1e12) >= self.config.get("cooldown_s", DEFAULT_COOLDOWN_S)
            if previous is None or escalated or cooled:
                new.append(alert)
                self._last_emitted[alert["id"]] = now
        cleared = [prev for key, prev in self._active.items() if key not in by_id]
        self._active = by_id
        return {"alerts": alerts, "new": new, "cleared": cleared, "active": list(by_id.values())}

    def reset(self) -> None:
        self._active.clear()


class HardwareService:
    """I1/I2 sidecar service: snapshot, alert state, saved rules and a light monitor thread."""

    def __init__(self, home: Path | str, reader: HardwareReader | None = None, features: Callable[[str], bool] | None = None, emit: Callable[[str, Any], None] | None = None, clock: Callable[[], float] = time.time):
        self.home = Path(home)
        self.reader = reader or HardwareReader()
        self.features = features or (lambda _fid: True)
        self.emit = emit or (lambda _name, _data: None)
        self.engine = HardwareAlertEngine(self.home, clock=clock)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._interval = 10.0

    # ---------- routes ----------
    def status(self) -> dict[str, Any]:
        snapshot = self.reader.snapshot()
        alerts_enabled = bool(self.features("I2"))
        result: dict[str, Any] = dict(snapshot)
        result["rules_enabled"] = alerts_enabled
        if alerts_enabled:
            state = self.engine.poll(snapshot)
            result["alerts"] = state["alerts"]
            result["new_alerts"] = state["new"]
            result["cleared_alerts"] = state["cleared"]
            result["rules"] = dict(self.engine.config)
            self._emit_alerts(state)
        else:
            result["alerts"] = []
            result["new_alerts"] = []
            result["cleared_alerts"] = []
        result["monitor"] = self.monitor_status()
        return result

    def _emit_alerts(self, state: dict[str, Any]) -> None:
        for alert in state["new"]:
            try:
                self.emit("hardware.alert", alert)
            except Exception:
                pass
        for alert in state["cleared"]:
            try:
                self.emit("hardware.alert_cleared", {"id": alert.get("id"), "key": alert.get("key"), "subject": alert.get("subject")})
            except Exception:
                pass

    def rules_get(self) -> dict[str, Any]:
        return dict(self.engine.config)

    def rules_set(self, patch: Any) -> dict[str, Any]:
        return self.engine.set_config(patch)

    # ---------- monitor thread ----------
    def monitor_status(self) -> dict[str, Any]:
        thread = self._thread
        return {"running": bool(thread is not None and thread.is_alive()), "interval_s": self._interval, "thread": "hardware-monitor"}

    def start_monitor(self, interval_s: Any = None) -> dict[str, Any]:
        if interval_s is not None:
            value = _number(interval_s)
            if value is None or value < 1 or value > 3600:
                raise HardwareError("interval_s must be a number from 1 to 3600.")
            self._interval = float(value)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self.monitor_status()
            self._stop = threading.Event()
            stop = self._stop
            self._thread = threading.Thread(target=self._loop, args=(stop,), name="hardware-monitor", daemon=True)
            self._thread.start()
        return self.monitor_status()

    def stop_monitor(self) -> dict[str, Any]:
        with self._lock:
            self._stop.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        return self.monitor_status()

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.poll_once()
            except Exception:
                pass
            stop.wait(self._interval)

    def poll_once(self) -> dict[str, Any]:
        """One monitor pass: read the snapshot, evaluate rules and emit alert events."""
        if not self.features("I2"):
            return {"ok": True, "alerts": [], "new": [], "cleared": []}
        snapshot = self.reader.snapshot()
        state = self.engine.poll(snapshot)
        self._emit_alerts(state)
        return {"ok": True, "alerts": state["alerts"], "new": state["new"], "cleared": state["cleared"]}

    def close(self) -> None:
        try:
            self.stop_monitor()
        except Exception:
            pass
