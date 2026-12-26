#!/usr/bin/env python3
"""Offline unit tests for contrib/fan-rpm-plugin/nvdriver_fan_rpm.py."""

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_PATH = REPO_ROOT / "contrib" / "fan-rpm-plugin" / "nvdriver_fan_rpm.py"

SPEC = importlib.util.spec_from_file_location("nvdriver_fan_rpm", PLUGIN_PATH)
assert SPEC and SPEC.loader
fan_plugin = importlib.util.module_from_spec(SPEC)
sys.modules["nvdriver_fan_rpm"] = fan_plugin
SPEC.loader.exec_module(fan_plugin)


SUPERMICRO_X9_SDR = """\
FAN1             | 41h | ok  | 29.1 | 1650 RPM
FAN2             | 42h | ok  | 29.2 | 750 RPM
FAN3             | 43h | ns  | 29.3 | No Reading
FAN4             | 44h | ns  | 29.4 | No Reading
FAN5             | 45h | ok  | 29.4 | 1200 RPM
FAN6             | 46h | ns  | 29.6 | No Reading
FAN7             | 47h | ok  | 29.7 | 975 RPM
FAN8             | 48h | ns  | 29.8 | No Reading
"""


class FanRpmPluginTests(unittest.TestCase):
    def test_parse_ipmi_sdr_fans_and_priority_fallback(self):
        fans = fan_plugin.parse_ipmi_sdr_fans(SUPERMICRO_X9_SDR)
        self.assertEqual(len(fans), 8)
        self.assertEqual(fans[0].name, "FAN1")
        self.assertEqual(fans[0].rpm, 1650)
        self.assertEqual(fans[2].name, "FAN3")
        self.assertIsNone(fans[2].rpm)

        # FAN3 has No Reading -> falls back to FAN1 (1650 RPM).
        chosen = fan_plugin.select_fan(fans, sensor_priority=["FAN3", "FAN1"])
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.name, "FAN1")
        self.assertEqual(chosen.rpm, 1650)

        # Explicit live sensor FAN5 is picked directly.
        chosen_fan5 = fan_plugin.select_fan(fans, sensor_priority=["FAN5"])
        self.assertIsNotNone(chosen_fan5)
        self.assertEqual(chosen_fan5.name, "FAN5")
        self.assertEqual(chosen_fan5.rpm, 1200)

        # Auto selection picks first positive RPM reading.
        chosen_auto = fan_plugin.select_fan(fans)
        self.assertIsNotNone(chosen_auto)
        self.assertEqual(chosen_auto.name, "FAN1")

        # 3-pin tachometer glitch (> max_valid_rpm) is skipped in favor of next valid sensor.
        glitchy = [
            fan_plugin.FanReading(source="ipmi", name="FAN1", rpm=19125),
            fan_plugin.FanReading(source="ipmi", name="FAN5", rpm=1200),
        ]
        chosen_clean = fan_plugin.select_fan(glitchy, sensor_priority=["FAN1", "FAN5"], max_valid_rpm=10000)
        self.assertIsNotNone(chosen_clean)
        self.assertEqual(chosen_clean.name, "FAN5")
        self.assertEqual(chosen_clean.rpm, 1200)

        # Single glitchy sensor is sanitized to rpm=None, status="glitch" (consistent in --once/--json).
        only_glitch = fan_plugin.select_fan(glitchy[:1], sensor_priority=["FAN1"], max_valid_rpm=10000)
        self.assertIsNotNone(only_glitch)
        self.assertIsNone(only_glitch.rpm)
        self.assertEqual(only_glitch.status, "glitch")

    def test_motherboard_hwmon_scan_and_nvdriver_publish_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Motherboard Super-I/O chip (nct6775)
            mb = Path(tmp) / "hwmon0"
            mb.mkdir()
            (mb / "name").write_text("nct6775\n", encoding="utf-8")
            (mb / "fan1_input").write_text("1420\n", encoding="utf-8")
            (mb / "fan1_label").write_text("CHA_FAN1\n", encoding="utf-8")
            (mb / "pwm1").write_text("128\n", encoding="utf-8")

            # nvdriver GPU hwmon node
            gpu = Path(tmp) / "hwmon1"
            gpu.mkdir()
            (gpu / "name").write_text("nvdriver\n", encoding="utf-8")
            (gpu / "temp1_input").write_text("42000\n", encoding="utf-8")
            (gpu / "power1_average").write_text("41500000\n", encoding="utf-8")
            (gpu / "gpc_clock_mhz").write_text("1290\n", encoding="utf-8")
            (gpu / "gpu_util_pct").write_text("15\n", encoding="utf-8")
            (gpu / "ext_fan_rpm").write_text("", encoding="utf-8")
            (gpu / "ext_fan_pct").write_text("", encoding="utf-8")

            mb_fans = fan_plugin.read_motherboard_hwmon_fans(hwmon_root=tmp)
            self.assertEqual(len(mb_fans), 1)
            self.assertEqual(mb_fans[0].chip, "nct6775")
            self.assertEqual(mb_fans[0].rpm, 1420)
            self.assertEqual(mb_fans[0].duty_pct, 50)
            self.assertEqual(mb_fans[0].label, "CHA_FAN1")

            gpus = fan_plugin.read_nvdriver_gpus(hwmon_root=tmp)
            self.assertEqual(len(gpus), 1)
            self.assertAlmostEqual(gpus[0].temp_c, 42.0)
            self.assertAlmostEqual(gpus[0].power_w, 41.5)
            self.assertEqual(gpus[0].gpc_mhz, 1290)

            updated = fan_plugin.publish_to_nvdriver(gpus, rpm=1420, duty_pct=50)
            self.assertEqual(updated, 1)
            self.assertEqual((gpu / "ext_fan_rpm").read_text(encoding="utf-8").strip(), "1420")
            self.assertEqual((gpu / "ext_fan_pct").read_text(encoding="utf-8").strip(), "50")

            fan_plugin.clear_nvdriver_ext_fan(gpus)
            self.assertEqual((gpu / "ext_fan_rpm").read_text(encoding="utf-8").strip(), "-1")
            self.assertEqual((gpu / "ext_fan_pct").read_text(encoding="utf-8").strip(), "-1")

    def test_cli_json_and_text_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            mb = Path(tmp) / "hwmon0"
            mb.mkdir()
            (mb / "name").write_text("it87\n", encoding="utf-8")
            (mb / "fan1_input").write_text("1800\n", encoding="utf-8")

            gpu = Path(tmp) / "hwmon1"
            gpu.mkdir()
            (gpu / "name").write_text("nvdriver\n", encoding="utf-8")
            (gpu / "temp1_input").write_text("51000\n", encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = fan_plugin.main(
                    ["--hwmon-root", tmp, "--source", "hwmon", "--max-rpm", "3600", "--json", "--all-fans"]
                )
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["cooling_fan"]["rpm"], 1800)
            self.assertEqual(data["cooling_fan_duty_pct"], 50)
            self.assertEqual(len(data["gpus"]), 1)
            self.assertEqual(len(data["all_fans"]), 1)


if __name__ == "__main__":
    unittest.main()
