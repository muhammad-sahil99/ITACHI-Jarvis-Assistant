"""Group I (hardware monitor) checks: real resource/sensor readers, rule-based alerts,
alert events to Chef, saved rules and the I1/I2 switches."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from jarvis_ai.bridge import BridgeError
from jarvis_ai.features import FeatureStore
from jarvis_ai.hardware import (
    HardwareAlertEngine, HardwareError, HardwareReader, HardwareService, cpu_percent_from_ticks,
    default_rules_config, parse_acpi_thermal, parse_dmi, parse_lhm_json, parse_meminfo, parse_nvidia_smi,
    parse_proc_stat, read_hwmon, read_thermal_zones,
)
from jarvis_ai.sidecar import Dispatcher


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_hwmon(root: Path) -> Path:
    base = root / "hwmon"
    core = base / "hwmon0"
    core.mkdir(parents=True)
    (core / "name").write_text("coretemp\n", encoding="utf-8")
    (core / "temp1_input").write_text("48000\n", encoding="utf-8")
    (core / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
    (core / "temp2_input").write_text("999999\n", encoding="utf-8")  # out of range: skipped
    (core / "temp3_input").write_text("not-a-number\n", encoding="utf-8")  # skipped
    fan = base / "hwmon1"
    fan.mkdir(parents=True)
    (fan / "name").write_text("nct6775\n", encoding="utf-8")
    (fan / "fan1_input").write_text("1250\n", encoding="utf-8")
    (fan / "fan1_label").write_text("CPU Fan\n", encoding="utf-8")
    (fan / "in0_input").write_text("1200\n", encoding="utf-8")
    (fan / "in0_label").write_text("Vcore\n", encoding="utf-8")
    (fan / "in1_input").write_text("3400\n", encoding="utf-8")
    return base


def make_proc(root: Path) -> Path:
    proc = root / "proc"
    proc.mkdir(parents=True)
    (proc / "stat").write_text("cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0 0 0\n", encoding="utf-8")
    (proc / "meminfo").write_text("MemTotal:       16000000 kB\nMemFree:         2000000 kB\nMemAvailable:    8000000 kB\n", encoding="utf-8")
    (proc / "cpuinfo").write_text("processor\t: 0\nmodel name\t: Test Core i7\n", encoding="utf-8")
    (proc / "uptime").write_text("1234.5 999.0\n", encoding="utf-8")
    (proc / "1").mkdir()
    (proc / "42").mkdir()
    (proc / "self").mkdir()
    return proc


class HardwareReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pure_parsers_handle_bad_and_good_input(self):
        self.assertEqual(parse_proc_stat("cpu  10 0 10 80 0 0 0 0 0 0\ncpu0 1 0 1 8 0 0 0 0 0 0\n"), (80.0, 100.0))
        self.assertEqual(parse_proc_stat("cpu  10 0 10 10\n"), (10.0, 30.0))  # four fields: user nice system idle
        self.assertIsNone(parse_proc_stat("intr 1 2 3\n"))
        self.assertIsNone(parse_proc_stat("cpu  a b c d\n"))
        # First sample = load since boot: idle 800 of 1000 -> 20%.
        self.assertAlmostEqual(cpu_percent_from_ticks(None, (800.0, 1000.0)), 20.0)
        # Delta sample: +10 idle of +200 total -> 95%.
        self.assertAlmostEqual(cpu_percent_from_ticks((800.0, 1000.0), (810.0, 1200.0)), 95.0)
        self.assertIsNone(cpu_percent_from_ticks(None, None))
        self.assertIsNone(cpu_percent_from_ticks((5.0, 5.0), (5.0, 5.0)))
        self.assertEqual(cpu_percent_from_ticks((0.0, 100.0), (100.0, 200.0)), 0.0)  # clamped

        mem = parse_meminfo("MemTotal: 1000 kB\nMemFree: 100 kB\nMemAvailable: 400 kB\n")
        self.assertEqual(mem, {"total_bytes": 1000 * 1024.0, "available_bytes": 400 * 1024.0, "used_bytes": 600 * 1024.0})
        self.assertIsNone(parse_meminfo("MemFree: 10 kB\n"))
        self.assertIsNone(parse_meminfo("garbage"))

        gpus = parse_nvidia_smi("NVIDIA GeForce RTX 4070, 55, 12, 1024, 12282\nbad line\n, 60, 1, 2, 3\n")
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["label"], "NVIDIA GeForce RTX 4070")
        self.assertEqual(gpus[0]["celsius"], 55.0)
        self.assertEqual(gpus[0]["utilization_percent"], 12.0)
        self.assertEqual(gpus[0]["memory_used_mb"], 1024.0)
        self.assertEqual(parse_nvidia_smi(""), [])

        lhm = parse_lhm_json(json.dumps([
            {"Name": "CPU Package", "SensorType": "Temperature", "Value": 61.5},
            {"Name": "CPU Fan", "SensorType": "Fan", "Value": 900},
            {"Name": "Vcore", "SensorType": "Voltage", "Value": 1.21},
            {"Name": "Bad", "SensorType": "Temperature", "Value": 5000},
            {"Name": "Weird", "SensorType": "Power", "Value": 55},
        ]))
        self.assertEqual(lhm["temperatures"], [{"source": "LibreHardwareMonitor", "label": "CPU Package", "celsius": 61.5}])
        self.assertEqual(lhm["fans"], [{"source": "LibreHardwareMonitor", "label": "CPU Fan", "rpm": 900}])
        self.assertEqual(lhm["voltages"], [{"source": "LibreHardwareMonitor", "label": "Vcore", "volts": 1.21}])
        self.assertEqual(parse_lhm_json("not json"), {"temperatures": [], "fans": [], "voltages": []})
        self.assertEqual(parse_lhm_json(json.dumps({"Name": "Solo", "SensorType": "Temperature", "Value": 40}))["temperatures"][0]["label"], "Solo")

        acpi = parse_acpi_thermal(json.dumps({"InstanceName": "Thermal Zone 0", "CurrentTemperature": 3132}))
        self.assertEqual(acpi[0]["source"], "ACPI")
        self.assertAlmostEqual(acpi[0]["celsius"], 40.1, places=1)  # 313.2 K - 273.15, rounded
        self.assertEqual(parse_acpi_thermal("[]"), [])

    def test_hwmon_and_thermal_zone_readers_use_real_files_and_skip_bad_values(self):
        base = make_hwmon(self.root)
        hw = read_hwmon(base)
        self.assertEqual(hw["temperatures"], [{"source": "hwmon:coretemp", "label": "Package id 0", "celsius": 48.0}])
        self.assertEqual(hw["fans"], [{"source": "hwmon:nct6775", "label": "CPU Fan", "rpm": 1250}])
        self.assertEqual([v["volts"] for v in hw["voltages"]], [1.2, 3.4])
        self.assertEqual(hw["voltages"][0]["label"], "Vcore")
        self.assertEqual(hw["sources"], ["hwmon:coretemp", "hwmon:nct6775"])
        self.assertEqual(read_hwmon(self.root / "missing")["temperatures"], [])

        thermal = self.root / "thermal"
        zone = thermal / "thermal_zone0"
        zone.mkdir(parents=True)
        (zone / "type").write_text("x86_pkg_temp\n", encoding="utf-8")
        (zone / "temp").write_text("52000\n", encoding="utf-8")
        bad = thermal / "thermal_zone1"
        bad.mkdir(parents=True)
        (bad / "temp").write_text("oops\n", encoding="utf-8")
        self.assertEqual(read_thermal_zones(thermal), [{"source": "thermal_zone", "label": "x86_pkg_temp", "celsius": 52.0}])

    def test_reader_builds_snapshot_from_readable_sources(self):
        proc = make_proc(self.root)
        hwmon = make_hwmon(self.root)
        dmi = self.root / "dmi"
        dmi.mkdir()
        (dmi / "board_vendor").write_text("Acme Corp\n", encoding="utf-8")
        (dmi / "board_name").write_text("TestBoard X1\n", encoding="utf-8")
        (dmi / "bios_version").write_text("1.2.3\n", encoding="utf-8")
        reader = HardwareReader(hwmon_root=hwmon, thermal_root=self.root / "none", dmi_root=dmi, proc_root=proc, platform_name="linux")
        snap = reader.snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["platform"], "linux")
        self.assertTrue(snap["collected_at"])
        res = snap["resources"]
        self.assertEqual(res["cpu_percent"], 20.0)  # idle 800 of 1000 ticks since boot
        self.assertEqual(res["cpu_model"], "Test Core i7")
        self.assertEqual(res["processes"], 2)  # pid dirs only
        self.assertEqual(res["uptime_s"], 1234.0)
        self.assertAlmostEqual(res["memory"]["percent"], 50.0, places=1)
        self.assertEqual(res["memory"]["total_gb"], 16.4)
        sensors = snap["sensors"]
        self.assertEqual(sensors["temperatures"][0]["celsius"], 48.0)
        self.assertEqual(sensors["fans"][0]["rpm"], 1250)
        self.assertEqual(sensors["available"], {"temperatures": True, "fans": True, "voltages": True, "gpus": False})
        self.assertTrue(sensors["partial"])  # GPU not found
        self.assertIn("No NVIDIA GPU reading was found.", sensors["notes"])
        self.assertEqual(snap["motherboard"], {"vendor": "Acme Corp", "board": "TestBoard X1", "bios": "1.2.3"})

        # Second sample uses the tick delta: write much busier ticks.
        (proc / "stat").write_text("cpu  300 0 100 900 0 0 0 0 0 0\n", encoding="utf-8")
        again = reader.resources()
        # Delta: total 300, idle 100 -> 200 busy / 300 = 66.7%.
        self.assertAlmostEqual(again["cpu_percent"], 66.7)

    def test_missing_sources_are_reported_not_invented(self):
        proc = make_proc(self.root)
        reader = HardwareReader(hwmon_root=self.root / "none", thermal_root=self.root / "none", dmi_root=self.root / "none", proc_root=proc, platform_name="linux")
        snap = reader.snapshot()
        sensors = snap["sensors"]
        self.assertEqual(sensors["temperatures"], [])
        self.assertEqual(sensors["fans"], [])
        self.assertEqual(sensors["voltages"], [])
        self.assertEqual(sensors["gpus"], [])
        self.assertFalse(sensors["available"]["temperatures"])
        self.assertTrue(sensors["partial"])
        self.assertEqual(len(sensors["notes"]), 4)
        self.assertEqual(snap["motherboard"], {})

    def test_live_snapshot_on_this_machine_has_real_resources(self):
        snap = HardwareReader().snapshot()
        self.assertTrue(snap["ok"])
        res = snap["resources"]
        self.assertGreaterEqual(res["cpu_count"], 1)
        self.assertIsNotNone(res["cpu_model"])
        self.assertGreater(res["memory"]["total_gb"], 0)
        self.assertGreater(res["memory"]["percent"], 0)
        self.assertTrue(res["disks"])
        self.assertGreater(res["disks"][0]["total_gb"], 0)
        self.assertTrue(0 <= res["disks"][0]["used_percent"] <= 100)
        sensors = snap["sensors"]
        for flag, note in (("temperatures", "temperature"), ("fans", "fan"), ("voltages", "voltage"), ("gpus", "GPU")):
            if not sensors["available"][flag]:
                self.assertTrue(any(note in n for n in sensors["notes"]), flag)


def snapshot(cpu=25.0, mem=40.0, disk=60.0, temp=55.0, gpu=60.0, fan=1200, **overrides):
    data = {
        "ok": True, "platform": "test", "collected_at": "2026-12-28T00:00:00+00:00",
        "resources": {
            "cpu_percent": cpu, "cpu_count": 8, "cpu_model": "Test CPU",
            "memory": {"total_gb": 16.0, "used_gb": 6.4, "available_gb": 9.6, "percent": mem},
            "disks": [{"mount": "C:\\", "total_gb": 500.0, "free_gb": 200.0, "used_percent": disk}],
            "uptime_s": 100.0, "processes": 120,
        },
        "sensors": {
            "temperatures": [{"source": "hwmon:coretemp", "label": "Package", "celsius": temp}] if temp is not None else [],
            "fans": [{"source": "hwmon:nct6775", "label": "CPU Fan", "rpm": fan}] if fan is not None else [],
            "voltages": [{"source": "hwmon:nct6775", "label": "Vcore", "volts": 1.2}],
            "gpus": [{"source": "nvidia-smi", "label": "GPU", "celsius": gpu, "utilization_percent": 10.0, "memory_used_mb": 100.0, "memory_total_mb": 8000.0}] if gpu is not None else [],
            "sources": ["hwmon:coretemp"], "notes": [],
            "available": {"temperatures": temp is not None, "fans": fan is not None, "voltages": True, "gpus": gpu is not None},
            "partial": False,
        },
        "motherboard": {"vendor": "Acme", "board": "Board"},
    }
    data.update(overrides)
    return data


class AlertEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.clock = Clock()
        self.engine = HardwareAlertEngine(self.home, clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_rules_cover_resources_sensors_and_fan(self):
        cfg = default_rules_config()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(sorted(cfg["rules"]), ["cpu_percent", "disk_percent", "fan_rpm", "gpu_temperature_c", "memory_percent", "temperature_c"])
        self.assertEqual(self.engine.config, cfg)
        self.assertEqual(self.engine.evaluate(snapshot()), [])

    def test_thresholds_make_warning_and_critical_alerts(self):
        alerts = self.engine.evaluate(snapshot(cpu=95.0, mem=96.0, disk=91.0, temp=85.0, gpu=91.0, fan=200))
        by_key = {a["key"]: a for a in alerts}
        self.assertEqual(by_key["cpu_percent"]["severity"], "warning")
        self.assertEqual(by_key["cpu_percent"]["threshold"], 90.0)
        self.assertEqual(by_key["memory_percent"]["severity"], "critical")
        self.assertEqual(by_key["disk_percent"]["severity"], "warning")
        self.assertEqual(by_key["temperature_c"]["severity"], "warning")
        self.assertEqual(by_key["temperature_c"]["subject"], "Package (hwmon:coretemp)")
        self.assertEqual(by_key["gpu_temperature_c"]["severity"], "critical")
        self.assertEqual(by_key["fan_rpm"]["severity"], "warning")  # low fan speed, not high
        self.assertEqual(by_key["fan_rpm"]["threshold"], 300.0)
        self.assertIn("CPU load is 95.0%", by_key["cpu_percent"]["message"])
        self.assertIn("C:\\", by_key["disk_percent"]["subject"])
        self.assertEqual(alerts[0]["severity"], "critical")  # sorted critical first
        # At or above critical: cpu 99 is critical.
        self.assertEqual({a["key"]: a["severity"] for a in self.engine.evaluate(snapshot(cpu=99.0))}, {"cpu_percent": "critical"})
        # Readings that do not exist make no alerts.
        self.assertEqual(self.engine.evaluate(snapshot(cpu=None, temp=None, gpu=None, fan=None, mem=None, disk=None)), [])

    def test_poll_dedups_escalates_repeats_after_cooldown_and_clears(self):
        first = self.engine.poll(snapshot(cpu=95.0))
        self.assertEqual(len(first["new"]), 1)
        self.assertEqual(first["new"][0]["severity"], "warning")
        self.assertEqual(len(first["active"]), 1)
        # Same alert again in the cooldown window: active, but not new.
        again = self.engine.poll(snapshot(cpu=95.0))
        self.assertEqual(again["new"], [])
        self.assertEqual(len(again["active"]), 1)
        # Escalation to critical is new at once, even inside the cooldown.
        worse = self.engine.poll(snapshot(cpu=99.0))
        self.assertEqual(len(worse["new"]), 1)
        self.assertEqual(worse["new"][0]["severity"], "critical")
        # Same critical inside the cooldown: not new. After the cooldown: new again.
        self.assertEqual(self.engine.poll(snapshot(cpu=99.0))["new"], [])
        self.clock.advance(301)
        repeated = self.engine.poll(snapshot(cpu=99.0))
        self.assertEqual(len(repeated["new"]), 1)
        # Back to normal: alert is reported as cleared once.
        normal = self.engine.poll(snapshot(cpu=20.0))
        self.assertEqual(normal["alerts"], [])
        self.assertEqual(len(normal["cleared"]), 1)
        self.assertEqual(normal["cleared"][0]["key"], "cpu_percent")
        self.assertEqual(self.engine.poll(snapshot(cpu=20.0))["cleared"], [])

    def test_rules_are_saved_validated_and_disabled_cleanly(self):
        path = self.home / "hardware_rules.json"
        saved = self.engine.set_config({"cooldown_s": 60, "rules": {"cpu_percent": {"warn": 70, "critical": 95}, "fan_rpm": {"warn": 500}}})
        self.assertEqual(saved["cooldown_s"], 60)
        self.assertEqual(saved["rules"]["cpu_percent"], {"warn": 70.0, "critical": 95.0})
        self.assertEqual(saved["rules"]["fan_rpm"], {"warn": 500.0, "critical": None})
        self.assertTrue(path.is_file())
        again = HardwareAlertEngine(self.home, clock=self.clock)
        self.assertEqual(again.config["rules"]["cpu_percent"]["warn"], 70.0)
        self.assertEqual(again.config["rules"]["memory_percent"]["warn"], 88.0)  # untouched rule kept
        self.assertEqual(len(again.evaluate(snapshot(cpu=75.0))), 1)

        before = again.config
        for patch in (
            {"rules": {"bogus": {"warn": 1}}}, {"rules": {"cpu_percent": {"warn": 0}}},
            {"rules": {"cpu_percent": {"warn": 90, "critical": 80}}}, {"cooldown_s": -5},
            {"enabled": "yes"}, {"rules": {"cpu_percent": {"warn": 90, "critical": 0}}}, {"rules": "no"},
        ):
            with self.assertRaises(HardwareError):
                again.set_config(patch)
            self.assertEqual(again.config, before)  # a bad patch changes nothing

        disabled = again.set_config({"enabled": False})
        self.assertFalse(disabled["enabled"])
        self.assertEqual(again.evaluate(snapshot(cpu=99.0, temp=120.0)), [])
        again.set_config({"enabled": True, "rules": {"cpu_percent": {"warn": 90, "critical": None}, "fan_rpm": {"warn": 300}}})
        self.assertEqual(again.evaluate(snapshot(cpu=99.0))[0]["severity"], "warning")  # critical level is off

        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(HardwareAlertEngine(self.home).config, default_rules_config())


class StubReader:
    def __init__(self, data):
        self.data = data

    def snapshot(self):
        return self.data


class HardwareSidecarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_routes_status_rules_and_switches(self):
        events = []
        disp = Dispatcher(self.home, emit=lambda name, data: events.append((name, data)))
        disp.hardware.reader = StubReader(snapshot(cpu=96.0, temp=85.0))
        out = disp.dispatch("hardware.status", {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["resources"]["cpu_percent"], 96.0)
        self.assertTrue(out["rules_enabled"])
        self.assertEqual({a["key"] for a in out["alerts"]}, {"cpu_percent", "temperature_c"})
        self.assertEqual(len(out["new_alerts"]), 2)
        self.assertEqual([e[0] for e in events], ["hardware.alert", "hardware.alert"])
        self.assertEqual(events[0][1]["severity"], "warning")
        self.assertIn("message", events[0][1])
        # Second status in the cooldown window: active alerts stay, new alerts are empty.
        second = disp.dispatch("hardware.status", {})
        self.assertEqual(len(second["alerts"]), 2)
        self.assertEqual(second["new_alerts"], [])
        self.assertEqual(len(events), 2)

        rules = disp.dispatch("hardware.rules", {})
        self.assertEqual(rules["rules"]["rules"]["cpu_percent"]["warn"], 90.0)
        changed = disp.dispatch("hardware.rules", {"patch": {"rules": {"cpu_percent": {"warn": 50, "critical": 99}}}})
        self.assertEqual(changed["rules"]["rules"]["cpu_percent"]["warn"], 50.0)
        with self.assertRaises(BridgeError) as ctx:
            disp.dispatch("hardware.rules", {"patch": {"rules": {"cpu_percent": {"warn": -1}}}})
        self.assertEqual(ctx.exception.code, "bad_request")

        self.assertEqual(disp.dispatch("tools.list", {})["hardware"], ["hardware.status"])

        # I2 off: no alerts and no rules changes, but the I1 snapshot still works.
        FeatureStore(self.home).set("I2", False)
        disp2 = Dispatcher(self.home)
        disp2.hardware.reader = StubReader(snapshot(cpu=99.0))
        out2 = disp2.dispatch("hardware.status", {})
        self.assertEqual(out2["alerts"], [])
        self.assertFalse(out2["rules_enabled"])
        with self.assertRaises(BridgeError) as ctx:
            disp2.dispatch("hardware.rules", {})
        self.assertEqual(ctx.exception.code, "feature_disabled")
        self.assertEqual(disp2.dispatch("tools.list", {})["hardware"], [])
        with self.assertRaises(BridgeError) as ctx:
            disp2.dispatch("hardware.monitor", {"enabled": True})
        self.assertEqual(ctx.exception.code, "feature_disabled")

        # I1 off: the whole monitor is off.
        FeatureStore(self.home).set("I1", False)
        disp3 = Dispatcher(self.home)
        with self.assertRaises(BridgeError) as ctx:
            disp3.dispatch("hardware.status", {})
        self.assertEqual(ctx.exception.code, "feature_disabled")
        with self.assertRaises(BridgeError) as ctx:
            disp3.dispatch("hardware.monitor", {"enabled": False})
        self.assertEqual(ctx.exception.code, "feature_disabled")

    def test_monitor_thread_emits_alert_and_stops_cleanly(self):
        events = []
        disp = Dispatcher(self.home, emit=lambda name, data: events.append((name, data)))
        disp.hardware.reader = StubReader(snapshot(cpu=99.0))
        disp.hardware.engine.reset()
        with self.assertRaises(BridgeError) as ctx:
            disp.dispatch("hardware.monitor", {"enabled": True, "interval_s": 0.1})
        self.assertEqual(ctx.exception.code, "bad_request")
        state = disp.dispatch("hardware.monitor", {"enabled": True, "interval_s": 1})
        self.assertTrue(state["monitor"]["running"])
        deadline = time.time() + 3.0
        while not events and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(any(name == "hardware.alert" and data["key"] == "cpu_percent" and data["severity"] == "critical" for name, data in events))
        stopped = disp.dispatch("hardware.monitor", {"enabled": False})
        self.assertFalse(stopped["monitor"]["running"])
        count = len(events)
        time.sleep(0.2)
        self.assertEqual(len(events), count)  # no alert events after stop
        disp.dispatch("system.shutdown", {})

    def test_service_poll_once_respects_i2_switch(self):
        home = Path(self.tmp.name) / "svc"
        service = HardwareService(home, reader=StubReader(snapshot(cpu=99.0)), features=lambda fid: fid != "I2")
        result = service.poll_once()
        self.assertEqual(result["new"], [])
        on = HardwareService(home, reader=StubReader(snapshot(cpu=99.0)), features=lambda fid: True)
        result = on.poll_once()
        self.assertEqual(result["new"][0]["key"], "cpu_percent")
        self.assertEqual(on.poll_once()["new"], [])
        on.close()


if __name__ == "__main__":
    unittest.main()
