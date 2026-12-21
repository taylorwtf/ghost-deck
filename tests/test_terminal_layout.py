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

from deck.lab import gates as lab_gates  # noqa: E402
from deck.lab import rf_room_map  # noqa: E402
from deck.lab import terminal_layout as tl  # noqa: E402
from deck.lab import wifi_motion_lab as wml  # noqa: E402
from deck.lab.gnss_probe import verify as gnss_verify  # noqa: E402
from deck.lab.optical_probe import (  # noqa: E402
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    REASON_DAEMON_LOCKED,
    STATUS_STANDBY,
    UNVERIFIED_ON_DEVICE_ASSUMPTIONS,
    probe as optical_probe,
    verify as optical_verify,
)
from deck.lab.rtl_sdr import probe as rtl_probe  # noqa: E402
from deck.lab.sensor_probe import (  # noqa: E402
    STATUS_READY,
    STATUS_STANDBY_NO_HARDWARE,
    probe as sensor_probe,
    verify as sensor_verify,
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


def _sample_gate_report() -> dict:
    return {
        "out_dir": "/data/local/lab/rfmap/out",
        "graduation_ready": False,
        "gates": [
            {
                "gate": 1,
                "name": "stationary_calibration",
                "status": "PASS",
                "reason": "baseline calibrated with 8 BSSIDs across 2.4 GHz and 5 GHz bands",
            },
            {
                "gate": 2,
                "name": "soak_20min_budget",
                "status": "PENDING",
                "reason": "no soak report found at /data/local/lab/rfmap/out/latest_soak.json",
            },
            {
                "gate": 3,
                "name": "offline_verification",
                "status": "FAIL",
                "reason": "peak total RSS 362.4 MB >= 350.0 MB budget; 1 OOM event(s) detected",
            },
            {
                "gate": 4,
                "name": "production_promotion",
                "status": "BLOCKED",
                "reason": "blocked until Gates 1, 2, and 3 all PASS",
            },
        ],
    }


def _sample_sensor_verify_report() -> dict:
    return {
        "passed": True,
        "tick_count": 320,
        "gravity": {
            "passed": True,
            "reason": "ok",
            "sample_count": 320,
            "in_bounds_count": 318,
            "out_of_bounds_count": 2,
            "mean_gravity_mps2": 9.8072,
            "max_consecutive_s": 31.8,
            "required_consecutive_s": 30.0,
        },
        "heading_sweep": {
            "passed": True,
            "reason": "ok",
            "sample_count": 180,
            "cardinal_min_error_deg": {"0": 1.2, "90": 2.4, "180": 0.9, "270": 3.1},
            "net_sweep_deg": 358.4,
            "max_step_deg": 12.5,
        },
        "barometer": {
            "passed": True,
            "mode": "LIVE",
            "reason": "ok",
            "statuses": ["LIVE"],
            "sample_count": 120,
            "min_hpa": 1012.31,
            "max_hpa": 1012.48,
            "delta_hpa": 0.17,
            "required_delta_hpa": 0.05,
        },
        "shutdown_cleanup": {
            "passed": True,
            "lock_released": True,
            "enable_nodes_disabled": True,
            "enable_checks": [
                {
                    "enable_path": "/sys/class/sensors/bmi160-accel/enable",
                    "current_value": "0",
                    "disabled": True,
                }
            ],
        },
    }


def _sample_rf_room_map_summary() -> dict:
    return {
        "status": "LIVE",
        "reason": "MULTI_BSSID_PERTURBATION",
        "occupancy_zone": "MULTI_SECTOR_TRANSIT",
        "confidence": 0.78,
        "active_sectors": ["N", "NE", "E"],
        "bssid_count": 6,
        "calibrated": True,
        "baseline_bssid_count": 8,
        "position_2d": {"x": 0.4215, "y": -0.1832},
        "position_3d": {
            "x": 0.4215,
            "y": -0.1832,
            "z_layer": "MID_TORSO_LINE_OF_SIGHT",
        },
    }


def _sample_rtl_probe_report() -> dict:
    return {
        "schema_version": 1,
        "ts": "2026-12-21T12:00:00Z",
        "overall_status": "PASS",
        "overall_reason": "sustained rtl_test passed within RSS and USB stability budgets",
        "power_mode": "powered-y-cable",
        "checks": {
            "otg_vbus": {"status": "PASS", "usb_reset_detected": False},
            "dev_bus_usb_permissions": {
                "status": "PASS",
                "reason": "rw access verified on /dev/bus/usb/001/002",
            },
            "sysfs_usb_visibility": {"status": "PASS"},
            "libusb_enumeration": {"status": "PASS"},
            "rtl_test": {
                "status": "PASS",
                "elapsed_sec": 60.0,
                "metrics": {
                    "tuner": "Rafael Micro R820T",
                    "ppm_offset": -1.5,
                    "total_lost_bytes": 0,
                },
            },
            "rss_budget": {
                "status": "PASS",
                "peak_total_rss_mb": 148.2,
                "budget_mb": 350.0,
            },
        },
        "rtl_devices": [{"vid_pid": "0bda:2838"}],
        "report_file": "/data/local/lab/rtl_sdr/out/probe_20261221T120000Z.json",
    }


def _sample_gnss_verify_report() -> dict:
    return {
        "out_dir": "/data/local/lab/gnss_probe/out",
        "passed": False,
        "checks": {
            "consecutive_3d_fixes": {
                "passed": True,
                "reason": "verified 14 consecutive valid 3D fixes (required >= 10)",
            },
            "unplug_replug_recovery": {
                "passed": False,
                "reason": "unplug-replug recovery incomplete (stage=1/3)",
            },
            "zero_mock_status": {
                "passed": True,
                "reason": "zero-mock status valid (state=LIVE_USB_NMEA)",
            },
            "modem_audit": {
                "passed": True,
                "reason": "read-only modem audit verified (diag_state=DIAG_BUSY_SKIPPED)",
            },
            "geojson_projection": {
                "passed": True,
                "reason": "projected 14 valid GeoJSON Point feature(s) via gnss table schema",
            },
            "lockfile_released": {
                "passed": True,
                "reason": "lockfile cleanly released",
            },
        },
    }


def _sample_optical_verify_report() -> dict:
    return {
        "status": "FAIL",
        "passed": False,
        "checks": {
            "luminance_delta": {"passed": True, "reason": "ok"},
            "motion_energy_spike": {"passed": False, "reason": "motion_spike_below_threshold"},
            "alert_correlation": {"passed": False, "reason": "no_aligned_rf_optical_witness"},
            "storage_and_lock": {"passed": True, "reason": "ok"},
        },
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

    def test_gate_report_all_tiers(self) -> None:
        report = _sample_gate_report()
        for banner in (
            "RFMAP-LAB GATES",
            "VAULT-SENTINEL GATES",
            "GNSS-LAB GATES",
            "RTL-LAB GATES",
        ):
            for w in (40, 60, 79, 80, 120):
                rendered = lab_gates.format_gate_report(report, banner, width=w)
                self._assert_all_lines_fit(rendered, w, f"gates:{banner}")
                self.assertEqual(
                    rendered,
                    lab_gates.format_gate_report(report, banner, width=w),
                )
                self.assertIn("BLOCKED", rendered)
                self.assertIn("PASS", rendered)

        narrow = lab_gates.format_gate_report(report, "RFMAP-LAB GATES", width=40)
        self.assertIn("[Gate 1]", narrow)
        self.assertNotIn("GATE ", narrow)

        wide = lab_gates.format_gate_report(report, "RFMAP-LAB GATES", width=80)
        self.assertIn("GATE", wide)
        self.assertIn("STATUS", wide)
        self.assertIn("REASON", wide)

    def test_sensor_verify_report_all_tiers_and_no_raw_dicts(self) -> None:
        report = _sample_sensor_verify_report()
        for w in (40, 60, 79, 80, 120):
            rendered = sensor_verify.format_verification_report(report, width=w)
            self._assert_all_lines_fit(rendered, w, "sensor_verify")
            self.assertEqual(
                rendered,
                sensor_verify.format_verification_report(report, width=w),
            )
            self.assertNotIn("{", rendered)
            self.assertNotIn("}", rendered)
            self.assertIn("PASS", rendered)

        narrow = sensor_verify.format_verification_report(report, width=40)
        self.assertIn("9-DOF & Baro Verify: PASS", narrow)
        wide = sensor_verify.format_verification_report(report, width=80)
        self.assertIn("Lab 9-DOF & Barometer Verification: PASS", wide)

    def test_rf_room_map_summary_all_tiers_and_no_raw_dicts(self) -> None:
        summary = _sample_rf_room_map_summary()
        for w in (40, 60, 79, 80, 120):
            rendered = rf_room_map.format_summary(summary, width=w)
            self._assert_all_lines_fit(rendered, w, "rf_room_map")
            self.assertEqual(rendered, rf_room_map.format_summary(summary, width=w))
            self.assertNotIn("{", rendered)
            self.assertNotIn("}", rendered)
            self.assertNotIn("['", rendered)
            self.assertIn("N, NE, E", rendered)
            self.assertIn("x=0.4215, y=-0.1832", rendered)

        narrow = rf_room_map.format_summary(summary, width=40)
        self.assertIn("Reason: MULTI_BSSID_PERTURBATION", narrow)
        self.assertIn("Confidence: 0.78", narrow)

        wide = rf_room_map.format_summary(summary, width=80)
        self.assertIn("RF Room Map Summary (read-only)", wide)
        self.assertIn("Confidence: 0.78", wide)

    def test_rtl_sdr_probe_summary_all_tiers(self) -> None:
        report = _sample_rtl_probe_report()
        for w in (40, 60, 79, 80, 120):
            rendered = rtl_probe.format_summary(report, width=w)
            self._assert_all_lines_fit(rendered, w, "rtl_sdr_probe")
            self.assertEqual(rendered, rtl_probe.format_summary(report, width=w))
            self.assertIn("0bda:2838", rendered)
            self.assertIn("R820T", rendered)

        narrow = rtl_probe.format_summary(report, width=40)
        self.assertIn("RTL-SDR Probe: PASS", narrow)
        wide = rtl_probe.format_summary(report, width=80)
        self.assertIn("RTL-SDR Lab Probe: PASS", wide)

    def test_gnss_verify_report_all_tiers(self) -> None:
        report = _sample_gnss_verify_report()
        for w in (40, 60, 79, 80, 120):
            rendered = gnss_verify.format_verification_report(report, width=w)
            self._assert_all_lines_fit(rendered, w, "gnss_verify")
            self.assertEqual(
                rendered,
                gnss_verify.format_verification_report(report, width=w),
            )
            self.assertIn("consecutive_3d_fixes", rendered)
            self.assertIn("modem_audit", rendered)

        narrow = gnss_verify.format_verification_report(report, width=40)
        self.assertIn("[consecutive_3d_fixes]", narrow)
        self.assertIn("[unplug_replug_recovery]", narrow)
        wide = gnss_verify.format_verification_report(report, width=80)
        self.assertIn("CHECK", wide)
        self.assertIn("REASON", wide)
        self.assertIn("unplug_replug_recovery", wide)

    def test_optical_verify_report_all_tiers(self) -> None:
        report = _sample_optical_verify_report()
        for w in (40, 60, 79, 80, 120):
            rendered = optical_verify.format_verification_report(report, width=w)
            self._assert_all_lines_fit(rendered, w, "optical_verify")
            self.assertEqual(
                rendered,
                optical_verify.format_verification_report(report, width=w),
            )
            self.assertIn("luminance_delta", rendered)
            self.assertIn("motion_energy_spike", rendered)

        narrow = optical_verify.format_verification_report(report, width=40)
        self.assertIn("[luminance_delta]", narrow)
        wide = optical_verify.format_verification_report(report, width=80)
        self.assertIn("Optical Probe Real-Signal Verification: FAIL", wide)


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

    def test_migrated_lab_clis_columns_env_and_json_invariance(self) -> None:
        td = tempfile.mkdtemp(prefix="term_layout_migrated_")
        self.addCleanup(shutil.rmtree, td, True)

        empty_jsonl = os.path.join(td, "empty.jsonl")
        with open(empty_jsonl, "w", encoding="utf-8") as fh:
            fh.write("")
        missing_state = os.path.join(td, "missing_state.json")
        missing_baseline = os.path.join(td, "missing_baseline.json")
        lock_file = os.path.join(td, "test.lock")
        out_dir = os.path.join(td, "out")
        os.makedirs(out_dir, exist_ok=True)

        base_env = dict(os.environ)
        base_env.pop("PYTHONPATH", None)

        cases = [
            (
                "rfmap.gates",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "rfmap", "gates.py"),
                    "--out-dir",
                    out_dir,
                ],
                {0, 1},
            ),
            (
                "vault_sentinel.gates",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "vault_sentinel", "gates.py"),
                    "--out-dir",
                    out_dir,
                ],
                {0, 1},
            ),
            (
                "gnss_probe.gates",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "gnss_probe", "gates.py"),
                    "--out-dir",
                    out_dir,
                ],
                {0, 1},
            ),
            (
                "rtl_sdr.gates",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "rtl_sdr", "gates.py"),
                    "--out-dir",
                    out_dir,
                ],
                {0, 1},
            ),
            (
                "sensor_probe.verify",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "sensor_probe", "verify.py"),
                    "--jsonl-file",
                    empty_jsonl,
                    "--state-file",
                    missing_state,
                    "--lock-file",
                    lock_file,
                ],
                {0, 1},
            ),
            (
                "rf_room_map.summary",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "rf_room_map.py"),
                    "--summary",
                    "--state-file",
                    missing_state,
                    "--baseline-file",
                    missing_baseline,
                ],
                {0},
            ),
            (
                "gnss_probe.verify",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "gnss_probe", "verify.py"),
                    "--out-dir",
                    out_dir,
                ],
                {0, 1},
            ),
            (
                "optical_probe.verify",
                [
                    sys.executable,
                    os.path.join(REPO_ROOT, "deck", "lab", "optical_probe", "verify.py"),
                    "--samples-jsonl",
                    empty_jsonl,
                    "--witness-jsonl",
                    empty_jsonl,
                    "--lock-file",
                    lock_file,
                ],
                {0, 1},
            ),
        ]

        for name, cmd, valid_rcs in cases:
            for cols in (40, 80):
                env_cols = dict(base_env, COLUMNS=str(cols))
                cp_text = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    env=env_cols,
                    check=False,
                )
                self.assertIn(
                    cp_text.returncode,
                    valid_rcs,
                    f"{name} exited {cp_text.returncode}: {cp_text.stderr}",
                )
                self.assertTrue(cp_text.stdout.strip(), f"{name} produced empty stdout")
                for line in cp_text.stdout.splitlines():
                    self.assertLessEqual(
                        tl.display_width(line),
                        cols,
                        f"{name} CLI text overflowed COLUMNS={cols}: {line!r}",
                    )
                if name in ("sensor_probe.verify", "rf_room_map.summary"):
                    self.assertNotIn("{", cp_text.stdout)
                    self.assertNotIn("}", cp_text.stdout)

            env_40 = dict(base_env, COLUMNS="40")
            env_120 = dict(base_env, COLUMNS="120")
            cp_json_40 = subprocess.run(
                cmd + ["--json"],
                capture_output=True,
                text=True,
                env=env_40,
                check=False,
            )
            cp_json_120 = subprocess.run(
                cmd + ["--json"],
                capture_output=True,
                text=True,
                env=env_120,
                check=False,
            )
            self.assertIn(cp_json_40.returncode, valid_rcs)
            self.assertEqual(cp_json_40.returncode, cp_json_120.returncode)
            self.assertEqual(
                json.loads(cp_json_40.stdout),
                json.loads(cp_json_120.stdout),
                f"{name} --json output differed across terminal widths",
            )


if __name__ == "__main__":
    unittest.main()
