"""Unit tests for inline USB charge-path telemetry across power_profile modules."""

from __future__ import annotations

import errno
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.power_profile import (
    ENV_OPT_IN,
    STATUS_OK,
    USB_TELEMETRY_ATTRS,
)
from deck.lab.power_profile.battery_guard import BatteryGuard
from deck.lab.power_profile.probe import (
    compute_charge_path_metrics,
    read_usb_telemetry,
    run_benchmark,
    run_capability_probe,
    sample_telemetry,
)
from deck.lab.power_profile.profiles import PowerProfileSession


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_sysfs(
    root: Path,
    *,
    battery_status: str = "Charging",
    battery_current_now: str = "-450000",
    battery_voltage_now: str = "4000000",
    battery_temp: str = "315",
    battery_capacity: str = "65",
    usb_nodes: dict[str, str] | None = None,
    include_usb_dir: bool = True,
) -> Path:
    """Create a synthetic sysfs tree with configurable battery and USB nodes."""
    cdir = root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
    _write_node(cdir / "scaling_governor", "interactive\n", 0o644)
    _write_node(
        cdir / "scaling_available_governors",
        "powersave interactive performance\n",
        0o444,
    )
    _write_node(cdir / "scaling_min_freq", "652800\n", 0o644)
    _write_node(cdir / "scaling_max_freq", "2016000\n", 0o644)
    _write_node(cdir / "cpuinfo_min_freq", "652800\n", 0o444)
    _write_node(cdir / "cpuinfo_max_freq", "2016000\n", 0o444)
    _write_node(
        cdir / "scaling_available_frequencies",
        "652800 1036800 1401600 1689600 2016000\n",
        0o444,
    )

    gpu = root / "class" / "devfreq" / "1c00000.qcom,kgsl-3d0"
    _write_node(gpu / "governor", "msm-adreno-tz\n", 0o644)
    _write_node(
        gpu / "available_governors",
        "powersave performance simple_ondemand msm-adreno-tz\n",
        0o444,
    )
    _write_node(gpu / "min_freq", "133330000\n", 0o644)
    _write_node(gpu / "max_freq", "650000000\n", 0o644)

    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", f"{battery_capacity}\n", 0o444)
    _write_node(bat / "voltage_now", f"{battery_voltage_now}\n", 0o444)
    _write_node(bat / "current_now", f"{battery_current_now}\n", 0o444)
    _write_node(bat / "temp", f"{battery_temp}\n", 0o444)
    _write_node(bat / "status", f"{battery_status}\n", 0o444)
    _write_node(bat / "charge_full", "7000000\n", 0o444)
    _write_node(bat / "charging_enabled", "1\n", 0o644)

    if include_usb_dir:
        usb = root / "class" / "power_supply" / "usb"
        usb.mkdir(parents=True, exist_ok=True)
        defaults = {
            "online": "1",
            "present": "1",
            "type": "USB_DCP",
            "voltage_now": "5000000",
            "current_now": "1000000",
            "input_current_max": "2000000",
            "current_max": "1500000",
        }
        nodes = defaults if usb_nodes is None else usb_nodes
        for attr, val in nodes.items():
            _write_node(usb / attr, f"{val}\n", 0o444)

    tz0 = root / "class" / "thermal" / "thermal_zone0"
    _write_node(tz0 / "type", "tsens_tz_sensor0\n", 0o444)
    _write_node(tz0 / "temp", "405\n", 0o444)

    return root


class TestReadUsbTelemetry(unittest.TestCase):
    def test_full_usb_sysfs_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            usb = read_usb_telemetry(str(sys_root))
            for attr in USB_TELEMETRY_ATTRS:
                self.assertIn(attr, usb)
            self.assertIs(usb["online"], True)
            self.assertIs(usb["present"], True)
            self.assertEqual(usb["type"], "USB_DCP")
            self.assertEqual(usb["voltage_now"], 5000000)
            self.assertEqual(usb["current_now"], 1000000)
            self.assertEqual(usb["input_current_max"], 2000000)
            self.assertEqual(usb["current_max"], 1500000)
            # (1000000 uA * 5000000 uV) / 1e9 == 5000 mW
            self.assertEqual(usb["mW"], 5000)

    def test_partial_usb_nodes_and_non_numeric_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                usb_nodes={
                    "online": "1",
                    "present": "invalid",
                    "type": "USB",
                    "voltage_now": "not_a_number",
                    "input_current_max": "",
                },
            )
            usb = read_usb_telemetry(str(sys_root))
            self.assertIs(usb["online"], True)
            self.assertIsNone(usb["present"])
            self.assertEqual(usb["type"], "USB")
            self.assertIsNone(usb["voltage_now"])
            self.assertIsNone(usb["current_now"])
            self.assertIsNone(usb["input_current_max"])
            self.assertIsNone(usb["current_max"])
            self.assertIsNone(usb["mW"])

    def test_disconnected_usb_and_missing_usb_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_off = _build_sysfs(
                Path(tmp) / "sys_off",
                usb_nodes={
                    "online": "0",
                    "present": "0",
                    "type": "Unknown",
                    "voltage_now": "0",
                    "current_now": "0",
                },
            )
            usb_off = read_usb_telemetry(str(sys_off))
            self.assertIs(usb_off["online"], False)
            self.assertIs(usb_off["present"], False)
            self.assertEqual(usb_off["mW"], 0)

            sys_missing = _build_sysfs(
                Path(tmp) / "sys_missing", include_usb_dir=False
            )
            usb_missing = read_usb_telemetry(str(sys_missing))
            for attr in USB_TELEMETRY_ATTRS:
                self.assertIsNone(usb_missing[attr])
            self.assertIsNone(usb_missing["mW"])

    def test_oserror_safety_during_usb_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")

            def _raise_oserror(_path: str) -> None:
                raise OSError(errno.EIO, "Input/output error")

            with mock.patch(
                "deck.lab.power_profile.probe.safe_read_text",
                side_effect=_raise_oserror,
            ):
                usb = read_usb_telemetry(str(sys_root))
            for attr in USB_TELEMETRY_ATTRS:
                self.assertIsNone(usb[attr])
            self.assertIsNone(usb["mW"])


class TestComputeChargePathMetrics(unittest.TestCase):
    def test_charging_polarity_both_kernel_conventions(self) -> None:
        usb = {"online": True, "mW": 5000}

        # Qualcomm convention: negative current_now while Charging
        cp_qcom = compute_charge_path_metrics(
            {"mW": -1800, "status": "Charging"}, usb
        )
        self.assertIs(cp_qcom["usb_online"], True)
        self.assertEqual(cp_qcom["usb_mW"], 5000)
        self.assertEqual(cp_qcom["battery_mW"], -1800)
        self.assertEqual(cp_qcom["net_system_mW"], 3200)
        self.assertEqual(cp_qcom["charge_efficiency_pct"], 36.0)

        # Standard Linux convention: positive current_now while Charging
        cp_std = compute_charge_path_metrics(
            {"mW": 1800, "status": "Charging"}, usb
        )
        self.assertEqual(cp_std["net_system_mW"], 3200)
        self.assertEqual(cp_std["charge_efficiency_pct"], 36.0)

    def test_discharging_polarity_while_usb_online(self) -> None:
        usb = {"online": True, "mW": 2000}

        # Heavy load: USB supplies 2000 mW and battery supplies 1200 mW
        cp_pos = compute_charge_path_metrics(
            {"mW": 1200, "status": "Discharging"}, usb
        )
        self.assertEqual(cp_pos["net_system_mW"], 3200)
        self.assertIsNone(cp_pos["charge_efficiency_pct"])

        cp_neg = compute_charge_path_metrics(
            {"mW": -1200, "status": "Discharging"}, usb
        )
        self.assertEqual(cp_neg["net_system_mW"], 3200)
        self.assertIsNone(cp_neg["charge_efficiency_pct"])

    def test_not_charging_and_full_states(self) -> None:
        usb = {"online": True, "mW": 3000}

        cp_full_zero = compute_charge_path_metrics(
            {"mW": 0, "status": "Full"}, usb
        )
        self.assertEqual(cp_full_zero["net_system_mW"], 3000)
        self.assertIsNone(cp_full_zero["charge_efficiency_pct"])

        cp_full_nonzero = compute_charge_path_metrics(
            {"mW": 200, "status": "Full"}, usb
        )
        self.assertIsNone(cp_full_nonzero["net_system_mW"])
        self.assertIsNone(cp_full_nonzero["charge_efficiency_pct"])

        cp_nc_zero = compute_charge_path_metrics(
            {"mW": 0, "status": "Not charging"}, usb
        )
        self.assertEqual(cp_nc_zero["net_system_mW"], 3000)
        self.assertIsNone(cp_nc_zero["charge_efficiency_pct"])

        cp_nc_discharge = compute_charge_path_metrics(
            {"mW": 500, "status": "Not charging"}, usb
        )
        self.assertEqual(cp_nc_discharge["net_system_mW"], 3500)
        self.assertIsNone(cp_nc_discharge["charge_efficiency_pct"])

    def test_offline_zero_negative_and_missing_inputs(self) -> None:
        # USB offline
        cp_off = compute_charge_path_metrics(
            {"mW": 1500, "status": "Discharging"}, {"online": False, "mW": 0}
        )
        self.assertIs(cp_off["usb_online"], False)
        self.assertIsNone(cp_off["net_system_mW"])
        self.assertIsNone(cp_off["charge_efficiency_pct"])

        # Zero or negative USB input power
        for bad_usb_mw in (0, -500, None):
            cp = compute_charge_path_metrics(
                {"mW": -1000, "status": "Charging"},
                {"online": True, "mW": bad_usb_mw},
            )
            self.assertIsNone(cp["net_system_mW"])
            self.assertIsNone(cp["charge_efficiency_pct"])

        # Unknown / missing battery status
        for bad_status in (None, "", "Unknown"):
            cp = compute_charge_path_metrics(
                {"mW": -1000, "status": bad_status},
                {"online": True, "mW": 5000},
            )
            self.assertIsNone(cp["net_system_mW"])
            self.assertIsNone(cp["charge_efficiency_pct"])

        # None inputs and bool rejection
        cp_none = compute_charge_path_metrics(None, None)
        self.assertIsNone(cp_none["usb_online"])
        self.assertIsNone(cp_none["usb_mW"])
        self.assertIsNone(cp_none["battery_mW"])
        self.assertIsNone(cp_none["net_system_mW"])
        self.assertIsNone(cp_none["charge_efficiency_pct"])

        cp_bool = compute_charge_path_metrics(
            {"mW": True, "status": "Charging"},
            {"online": True, "mW": True},
        )
        self.assertIsNone(cp_bool["usb_mW"])
        self.assertIsNone(cp_bool["battery_mW"])
        self.assertIsNone(cp_bool["net_system_mW"])


class TestTelemetryAndLogSchemas(unittest.TestCase):
    def test_sample_telemetry_and_capability_probe_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            snap = sample_telemetry(str(sys_root))
            self.assertIn("usb", snap)
            self.assertIn("charge_path", snap)
            self.assertEqual(snap["usb"]["mW"], 5000)
            self.assertEqual(snap["charge_path"]["net_system_mW"], 3200)
            self.assertEqual(snap["charge_path"]["charge_efficiency_pct"], 36.0)

            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            self.assertEqual(manifest["status"], STATUS_OK)
            summary = manifest["summary"]
            self.assertIs(summary["usb_online"], True)
            self.assertEqual(summary["usb_mW"], 5000)
            self.assertEqual(summary["net_system_mW"], 3200)
            self.assertEqual(summary["usb_mw_stats"], {"min": 5000, "max": 5000, "mean": 5000.0})
            self.assertEqual(
                summary["net_system_mw_stats"],
                {"min": 3200, "max": 3200, "mean": 3200.0},
            )

    def test_benchmark_jsonl_and_summary_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            log_path = os.path.join(tmp, "bench.jsonl")
            bench = run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                max_samples=2,
            )
            self.assertEqual(bench["status"], STATUS_OK)
            self.assertEqual(bench["samples"], 2)
            self.assertEqual(bench["valid_usb_mw_samples"], 2)
            self.assertEqual(bench["usb_mw_stats"], {"min": 5000, "max": 5000, "mean": 5000.0})
            self.assertEqual(bench["valid_net_system_mw_samples"], 2)
            self.assertEqual(
                bench["net_system_mw_stats"],
                {"min": 3200, "max": 3200, "mean": 3200.0},
            )

            records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(records), 2)
            for rec in records:
                self.assertEqual(rec["event"], "baseline_sample")
                self.assertEqual(rec["usb"]["mW"], 5000)
                self.assertEqual(rec["charge_path"]["net_system_mW"], 3200)

            # Partial USB nodes -> stats should be None without crashing
            sys_partial = _build_sysfs(
                Path(tmp) / "sys_partial",
                usb_nodes={"online": "1", "present": "1", "type": "USB_DCP"},
            )
            log_partial = os.path.join(tmp, "bench_partial.jsonl")
            bench2 = run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_partial),
                log_path=log_partial,
                env={ENV_OPT_IN: "1"},
                max_samples=2,
            )
            self.assertEqual(bench2["valid_usb_mw_samples"], 0)
            self.assertEqual(bench2["usb_mw_stats"], {"min": None, "max": None, "mean": None})
            self.assertEqual(
                bench2["net_system_mw_stats"], {"min": None, "max": None, "mean": None}
            )

    def test_profile_session_logs_battery_usb_and_charge_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            log_path = os.path.join(tmp, "profile.jsonl")
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "profiles.lock"),
                snapshot_path=os.path.join(tmp, "snapshot.json"),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["baseline_usb_mW"], 5000)
            self.assertEqual(res["baseline_net_system_mW"], 3200)
            self.assertEqual(res["baseline_usb"]["mW"], 5000)
            self.assertEqual(res["baseline_charge_path"]["charge_efficiency_pct"], 36.0)

            records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            applied_recs = [r for r in records if r["event"] == "profile_applied"]
            sample_recs = [r for r in records if r["event"] == "profile_sample"]
            self.assertEqual(len(applied_recs), 1)
            self.assertGreaterEqual(len(sample_recs), 1)

            for rec in applied_recs + sample_recs:
                self.assertEqual(
                    rec["battery"],
                    {
                        "voltage_now": "4000000",
                        "current_now": "-450000",
                        "temp": "315",
                        "status": "Charging",
                        "capacity_pct": 65,
                    },
                )
                self.assertEqual(rec["usb"]["mW"], 5000)
                self.assertEqual(rec["charge_path"]["net_system_mW"], 3200)
                self.assertEqual(rec["charge_path"]["charge_efficiency_pct"], 36.0)

    def test_battery_guard_tick_logs_battery_usb_charge_path_and_handles_oserror(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys")
            log_path = os.path.join(tmp, "guard.jsonl")
            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                log_path=log_path,
                guard_state_path=os.path.join(tmp, "guard.state"),
                interval_seconds=0.05,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)

            records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            tick_recs = [r for r in records if r["event"] == "guard_tick"]
            self.assertEqual(len(tick_recs), 1)
            tick = tick_recs[0]
            self.assertEqual(
                tick["battery"],
                {
                    "voltage_now": "4000000",
                    "current_now": "-450000",
                    "temp": "315",
                    "status": "Charging",
                },
            )
            self.assertEqual(tick["usb"]["mW"], 5000)
            self.assertEqual(tick["charge_path"]["net_system_mW"], 3200)

            # Verify BatteryGuard never crashes if read_usb_telemetry raises OSError
            log_path_err = os.path.join(tmp, "guard_err.jsonl")
            guard_err = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard_err.lock"),
                log_path=log_path_err,
                guard_state_path=os.path.join(tmp, "guard_err.state"),
                interval_seconds=0.05,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_usb_telemetry",
                side_effect=OSError(errno.EIO, "USB sysfs read failed"),
            ):
                res_err = guard_err.run(once=True)
            self.assertEqual(res_err["status"], STATUS_OK)
            err_ticks = [
                json.loads(line)
                for line in Path(log_path_err).read_text(encoding="utf-8").splitlines()
                if json.loads(line)["event"] == "guard_tick"
            ]
            self.assertEqual(len(err_ticks), 1)
            self.assertIsNone(err_ticks[0]["charge_path"]["net_system_mW"])


if __name__ == "__main__":
    unittest.main()
