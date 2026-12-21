"""Tests for shared stdlib terminal layout utility and tiered probe renderers."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck.lab import terminal_layout as tl  # noqa: E402
from deck.lab import wifi_motion_lab as wml  # noqa: E402
from deck.lab.optical_probe import (  # noqa: E402
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    REASON_DAEMON_LOCKED,
    STATUS_STANDBY,
    UNVERIFIED_ON_DEVICE_ASSUMPTIONS,
    probe as optical_probe,
)
from deck.lab.sensor_probe import (  # noqa: E402
    STATUS_READY,
    STATUS_STANDBY_NO_HARDWARE,
    probe as sensor_probe,
)


def _sample_sensor_report() -> dict:
    return {
        "sysfs": {
            "mounted": True,
            "sys_root": "/sys",
            "reason": "mounted rw sysfs filesystem",
        },
        "android_bridge": {
            "status": "LIVE",
            "bridge_path": "/data/local/lab/sensor_bridge/sensors.json",
            "error": None,
        },
        "discovered_input_devices": [{"name": "bmi160-accel", "event": "/dev/input/event1"}],
        "discovered_sysfs_sensors": [{"name": "bmi160-accel"}],
        "discovered_iio_devices": [{"path": "/sys/bus/iio/devices/iio:device0"}],
        "sensors": {
            "accel": {
                "status": STATUS_READY,
                "source_kind": "iio",
                "scale": 0.002395,
                "scale_source": "sysfs_in_accel_scale",
                "iio_device_path": "/sys/bus/iio/devices/iio:device0/in_accel_x_raw",
                "evdev_path": None,
                "sysfs_enable_path": "/sys/class/sensors/bmi160-accel/enable",
                "bridge_path": None,
            },
            "gyro": {
                "status": STATUS_READY,
                "source_kind": "android_bridge",
                "scale": 1.0,
                "scale_source": "bridge_si_rad_s",
                "iio_device_path": None,
                "evdev_path": None,
                "sysfs_enable_path": None,
                "bridge_path": "/data/local/lab/sensor_bridge/sensors.json",
            },
            "mag": {
                "status": STATUS_READY,
                "source_kind": "evdev",
                "scale": 0.15,
                "scale_source": "datasheet_ak09911c",
                "iio_device_path": None,
                "evdev_path": "/dev/input/event3",
                "sysfs_enable_path": "/sys/class/sensors/ak09911c-mag/enable",
                "bridge_path": None,
            },
            "baro": {
                "status": STATUS_STANDBY_NO_HARDWARE,
                "source_kind": "none",
                "scale": 1.0,
                "scale_source": "uncalibrated",
                "iio_device_path": None,
                "evdev_path": None,
                "sysfs_enable_path": None,
                "bridge_path": None,
            },
        },
        "activation_test": [
            {
                "sensor_type": "accel",
                "enable_path": "/sys/class/sensors/bmi160-accel/enable",
                "enabled": True,
                "disabled": True,
                "error": None,
            }
        ],
    }


def _sample_wifi_summary() -> dict:
    return {
        "state": "MOTION",
        "link_status": "LIVE",
        "reason": "VARIANCE_EXCEEDED",
        "source": "signal_poll",
        "sensing_mode": "associated",
        "bssid": "aa:bb:cc:dd:ee:01",
        "roam_count": 2,
        "ambient_bssid_count": 7,
        "ts": "2026-12-20T18:15:30-0800",
        "age_s": 1.4,
        "stale": True,
        "rssi_dbm": -61.0,
        "ewma_dbm": -55.2,
        "variance": 6.42,
        "std_dbm": 2.53,
        "z_score": -3.14,
        "window_samples": 40,
        "short_window_samples": 20,
        "warmup_complete": True,
        "samples_total": 1280,
        "samples_live": 1274,
        "samples_dropped": 6,
        "drop_rate_pct": 0.47,
        "reconnect_count": 1,
        "recent_transitions": [
            {
                "ts": "2026-12-20T18:15:25-0800",
                "prev_state": "STATIONARY",
                "state": "MOTION",
                "reason": "VARIANCE_EXCEEDED",
                "rssi_dbm": -61.0,
                "variance": 6.42,
                "z_score": -3.14,
            },
            {
                "ts": "2026-12-20T18:14:10-0800",
                "prev_state": "WARMUP",
                "state": "STATIONARY",
                "reason": "BASELINE_STABLE",
                "rssi_dbm": -55.1,
                "variance": 0.41,
                "z_score": 0.12,
            },
        ],
    }


def _sample_optical_report() -> dict:
    return {
        "stage": "A",
        "ts": 1700000000.0,
        "status": STATUS_STANDBY,
        "reason": REASON_DAEMON_LOCKED,
        "ownership": {
            "status": STATUS_STANDBY,
            "reason": REASON_DAEMON_LOCKED,
            "ownership_class": OWNERSHIP_ANDROID_DAEMON_LOCKED,
            "recommended_backend": "camera2_bridge",
            "on_device_verified": False,
        },
        "dev_video": [{"path": "/dev/video0"}],
        "dev_media": [{"path": "/dev/media0"}],
        "sysfs_video4linux": [{"name": "msm_vidc_vdec"}],
        "dumpsys_media_camera": {
            "available": False,
            "error": "dumpsys binary unavailable inside chroot namespace",
        },
        "sysfs_leds": [
            {"name": "led:torch_0", "is_camera_flash_candidate": True},
            {"name": "lcd-backlight", "is_camera_flash_candidate": False},
        ],
        "camera_daemons": [{"name": "mm-qcamera-daemon", "pid": 512}],
        "unverified_on_device_assumptions": list(UNVERIFIED_ON_DEVICE_ASSUMPTIONS),
    }


class TestTerminalLayoutCore(unittest.TestCase):
    def test_stdlib_only_imports(self) -> None:
        layout_path = os.path.join(REPO_ROOT, "deck", "lab", "terminal_layout.py")
        with open(layout_path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=layout_path)

        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])

        stdlib_names = set(getattr(sys, "stdlib_module_names", ()))
        for mod in imported:
            self.assertIn(mod, stdlib_names, f"Non-stdlib import detected: {mod}")
        self.assertNotIn("subprocess", imported)

    def test_width_resolution_precedence_and_non_tty_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"COLUMNS": "64"}, clear=False):
            with mock.patch(
                "deck.lab.terminal_layout.shutil.get_terminal_size",
                return_value=os.terminal_size((120, 40)),
            ):
                # 1. Explicit width wins over COLUMNS and get_terminal_size
                self.assertEqual(tl.resolve_terminal_width(width=40), 40)
                # 2. COLUMNS wins over shutil.get_terminal_size when width is None
                self.assertEqual(tl.resolve_terminal_width(width=None), 64)

        # 3. Invalid/non-positive COLUMNS falls through to shutil.get_terminal_size
        with mock.patch.dict(os.environ, {"COLUMNS": "not-a-number"}, clear=False):
            with mock.patch(
                "deck.lab.terminal_layout.shutil.get_terminal_size",
                return_value=os.terminal_size((100, 30)),
            ):
                self.assertEqual(tl.resolve_terminal_width(), 100)

        with mock.patch.dict(os.environ, {"COLUMNS": "0"}, clear=False):
            with mock.patch(
                "deck.lab.terminal_layout.shutil.get_terminal_size",
                return_value=os.terminal_size((92, 30)),
            ):
                self.assertEqual(tl.resolve_terminal_width(), 92)

        # 4. Non-TTY fallback defaults to 80 when COLUMNS is unset and detection fails
        env_without_cols = dict(os.environ)
        env_without_cols.pop("COLUMNS", None)
        with mock.patch.dict(os.environ, env_without_cols, clear=True):
            with mock.patch(
                "deck.lab.terminal_layout.shutil.get_terminal_size",
                side_effect=OSError("not a tty"),
            ):
                self.assertEqual(tl.resolve_terminal_width(), 80)

    def test_layout_tier_boundaries(self) -> None:
        self.assertEqual(tl.select_layout_tier(40), tl.TIER_NARROW)
        self.assertEqual(tl.select_layout_tier(59), tl.TIER_NARROW)
        self.assertEqual(tl.select_layout_tier(60), tl.TIER_COMPACT)
        self.assertEqual(tl.select_layout_tier(79), tl.TIER_COMPACT)
        self.assertEqual(tl.select_layout_tier(80), tl.TIER_WIDE)
        self.assertEqual(tl.select_layout_tier(120), tl.TIER_WIDE)

    def test_unicode_display_width_truncate_and_wrap(self) -> None:
        self.assertEqual(tl.display_width("abc"), 3)
        # CJK full-width characters take 2 cells each
        self.assertEqual(tl.display_width("計測"), 4)
        # Combining acute accent takes 0 cells
        self.assertEqual(tl.display_width("e\u0301"), 1)

        truncated = tl.truncate_text("計測デバイス状態確認", 7)
        self.assertLessEqual(tl.display_width(truncated), 7)
        self.assertTrue(truncated.endswith("..."))

        wrapped = tl.wrap_text("計測デバイス状態確認 /sys/bus/iio/devices/iio:device0", 12)
        self.assertTrue(wrapped)
        for line in wrapped:
            self.assertLessEqual(tl.display_width(line), 12)


class TestProbeFormatterWidthCompliance(unittest.TestCase):
    def _assert_all_lines_fit(self, output: str, max_width: int, label: str) -> None:
        lines = output.splitlines()
        self.assertTrue(lines, f"{label}: expected non-empty output")
        for idx, line in enumerate(lines, start=1):
            w = tl.display_width(line)
            self.assertLessEqual(
                w,
                max_width,
                f"{label} (width={max_width}) line {idx} overflowed ({w} cols): {line!r}",
            )

    def test_sensor_probe_inventory_all_tiers(self) -> None:
        report = _sample_sensor_report()
        for w in (40, 60, 79, 80, 120):
            rendered = sensor_probe.format_inventory_table(report, width=w)
            self._assert_all_lines_fit(rendered, w, "sensor_probe")
            # Deterministic output
            self.assertEqual(rendered, sensor_probe.format_inventory_table(report, width=w))
            self.assertIn("accel", rendered)
            self.assertIn("baro", rendered)

        # Narrow tier (< 60) uses stacked key-value cards
        narrow = sensor_probe.format_inventory_table(report, width=40)
        self.assertIn("[accel]", narrow)
        self.assertNotIn("SENSOR ", narrow)

        # Compact (60-79) and Wide (>= 80) render aligned tables with headers
        compact = sensor_probe.format_inventory_table(report, width=60)
        self.assertIn("SENSOR", compact)
        self.assertIn("STATUS", compact)

        wide = sensor_probe.format_inventory_table(report, width=80)
        self.assertIn("android brg : LIVE", wide)
        self.assertIn("android_bridge", wide)
        self.assertIn("SENSOR", wide)

    def test_wifi_motion_summary_all_tiers(self) -> None:
        summary = _sample_wifi_summary()
        for w in (40, 60, 79, 80, 120):
            rendered = wml.format_summary(summary, width=w)
            self._assert_all_lines_fit(rendered, w, "wifi_motion_lab")
            self.assertEqual(rendered, wml.format_summary(summary, width=w))
            self.assertIn("MOTION", rendered)
            self.assertIn("aa:bb:cc:dd:ee:01", rendered)

        # Narrow tier (< 60) uses stacked key-value fields and transition cards
        narrow = wml.format_summary(summary, width=40)
        self.assertIn("BSSID: aa:bb:cc:dd:ee:01", narrow)
        self.assertIn("[STATIONARY -> MOTION]", narrow)

        # Wide tier (>= 80) preserves aligned summary labels
        wide = wml.format_summary(summary, width=80)
        self.assertIn("Wi-Fi Motion Lab Summary", wide)
        self.assertIn("Roams: 2", wide)

    def test_optical_probe_report_all_tiers(self) -> None:
        report = _sample_optical_report()
        for w in (40, 60, 79, 80, 120):
            rendered = optical_probe.format_report_table(report, width=w)
            self._assert_all_lines_fit(rendered, w, "optical_probe")
            self.assertEqual(rendered, optical_probe.format_report_table(report, width=w))
            self.assertIn("camera2_bridge", rendered)

        # Narrow tier (< 60) adapts banner below 60 columns
        narrow = optical_probe.format_report_table(report, width=40)
        self.assertIn("Stage A Optical Probe", narrow)


class TestCliEnvAndJsonInvariance(unittest.TestCase):
    def test_cli_columns_env_and_json_invariance(self) -> None:
        td = tempfile.mkdtemp(prefix="term_layout_cli_")
        self.addCleanup(shutil.rmtree, td, True)

        sys_root = os.path.join(td, "sys")
        proc_root = os.path.join(td, "proc")
        dev_root = os.path.join(td, "dev")
        os.makedirs(sys_root, exist_ok=True)
        os.makedirs(proc_root, exist_ok=True)
        os.makedirs(dev_root, exist_ok=True)

        state_file = os.path.join(td, "wifi_state.json")
        events_file = os.path.join(td, "wifi_events.jsonl")

        base_env = dict(os.environ)
        base_env.pop("PYTHONPATH", None)

        cases = [
            (
                "sensor_probe",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "probe.py"),
                    "--sys-root",
                    sys_root,
                    "--proc-root",
                    proc_root,
                    "--dev-root",
                    dev_root,
                    "--backend",
                    "sysfs",
                ],
                ("ts",),
            ),
            (
                "wifi_motion_lab",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "wifi_motion_lab.py"),
                    "--summary",
                    "--state-file",
                    state_file,
                    "--events-file",
                    events_file,
                ],
                (),
            ),
            (
                "optical_probe",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "optical_probe", "probe.py"),
                    "--dev-root",
                    dev_root,
                    "--sys-root",
                    sys_root,
                    "--proc-root",
                    proc_root,
                ],
                ("ts",),
            ),
        ]

        for name, cmd, volatile_keys in cases:
            # Verify text mode respects COLUMNS=40
            env_40 = dict(base_env, COLUMNS="40")
            cp_text = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env_40,
                check=True,
            )
            for line in cp_text.stdout.splitlines():
                self.assertLessEqual(
                    tl.display_width(line),
                    40,
                    f"{name} CLI text overflowed COLUMNS=40: {line!r}",
                )

            # Verify --json output is valid and invariant across COLUMNS=40 vs COLUMNS=120
            env_120 = dict(base_env, COLUMNS="120")
            cp_json_40 = subprocess.run(
                cmd + ["--json"],
                capture_output=True,
                text=True,
                env=env_40,
                check=True,
            )
            cp_json_120 = subprocess.run(
                cmd + ["--json"],
                capture_output=True,
                text=True,
                env=env_120,
                check=True,
            )
            parsed_40 = json.loads(cp_json_40.stdout)
            parsed_120 = json.loads(cp_json_120.stdout)
            for k in volatile_keys:
                parsed_40.pop(k, None)
                parsed_120.pop(k, None)
            self.assertEqual(
                parsed_40,
                parsed_120,
                f"{name} --json output differed across terminal widths",
            )


if __name__ == "__main__":
    unittest.main()
