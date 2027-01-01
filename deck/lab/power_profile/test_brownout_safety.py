"""Unit tests for shared brownout, USB rail, battery health, and thermal safety monitor."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List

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
    read_battery_telemetry,
    read_usb_telemetry,
    run_benchmark,
    sample_telemetry,
)
from deck.lab.power_profile.profiles import PowerProfileSession
from deck.lab.power_profile.safety import (
    REASON_BATTERY_HEALTH_FAULT,
    REASON_BATTERY_OVERTEMP,
    REASON_SOC_OVERTEMP,
    REASON_UNDERVOLTAGE,
    REASON_USB_RAIL_COLLAPSE,
    REASON_VOLTAGE_SAG,
    SafetyMonitor,
    SafetyThresholds,
)


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        os.chmod(path, 0o644)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_sysfs(
    root: Path,
    *,
    capacity: str = "65",
    voltage_now: str = "4100000",
    current_now: str = "-450000",
    bat_temp: str = "315",
    health: str | None = "Good",
    usb_online: str = "1",
    usb_present: str = "1",
    usb_voltage_now: str | None = "5000000",
    soc_temp_deci: str = "415",
    pmic_value: str = "1",
) -> Path:
    """Create a synthetic TB-X704V sysfs tree for safety tests."""
    for cpu in ("cpu0", "cpu4"):
        cdir = root / "devices" / "system" / "cpu" / cpu / "cpufreq"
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
    _write_node(
        gpu / "available_frequencies",
        "133330000 216000000 320000000 400000000 510000000 650000000\n",
        0o444,
    )

    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", f"{capacity}\n", 0o444)
    _write_node(bat / "voltage_now", f"{voltage_now}\n", 0o444)
    _write_node(bat / "current_now", f"{current_now}\n", 0o444)
    _write_node(bat / "temp", f"{bat_temp}\n", 0o444)
    _write_node(bat / "status", "Charging\n", 0o444)
    _write_node(bat / "charge_full", "7000000\n", 0o444)
    _write_node(bat / "charging_enabled", f"{pmic_value}\n", 0o644)
    if health is not None:
        _write_node(bat / "health", f"{health}\n", 0o444)

    usb = root / "class" / "power_supply" / "usb"
    _write_node(usb / "online", f"{usb_online}\n", 0o444)
    _write_node(usb / "present", f"{usb_present}\n", 0o444)
    _write_node(usb / "type", "USB_DCP\n", 0o444)
    _write_node(usb / "current_now", "900000\n", 0o444)
    _write_node(usb / "input_current_max", "1000000\n", 0o644)
    _write_node(usb / "current_max", "1500000\n", 0o444)
    if usb_voltage_now is not None:
        _write_node(usb / "voltage_now", f"{usb_voltage_now}\n", 0o444)

    tz0 = root / "class" / "thermal" / "thermal_zone0"
    _write_node(tz0 / "type", "tsens_tz_sensor0\n", 0o444)
    _write_node(tz0 / "temp", f"{soc_temp_deci}\n", 0o444)

    return root


class TestSafetyMonitorUnit(unittest.TestCase):
    def test_thresholds_validation(self) -> None:
        with self.assertRaises(ValueError):
            SafetyThresholds(voltage_floor_mv=float("nan"))
        with self.assertRaises(ValueError):
            SafetyThresholds(voltage_sag_delta_mv=0.0)
        with self.assertRaises(ValueError):
            SafetyThresholds(voltage_sag_samples=0)
        with self.assertRaises(ValueError):
            SafetyThresholds(voltage_sag_samples=True)  # type: ignore[arg-type]

    def test_normal_fixture_values_never_false_trip(self) -> None:
        monitor = SafetyMonitor()
        for temp in ("315", "310"):
            ev = monitor.evaluate(
                battery={"voltage_now": "4100000", "temp": temp, "health": "Good"},
                usb={"online": "1", "present": "1"},
                max_temp_c=41.5,
            )
            self.assertFalse(ev.tripped)
            self.assertEqual(ev.reasons, ())
            self.assertIsNone(ev.primary_reason)
        summary = monitor.summary()
        self.assertEqual(summary["min_voltage_mv"], 4100.0)
        self.assertEqual(summary["max_dv_drop_mv"], 0.0)
        self.assertEqual(summary["brownout_event_count"], 0)
        self.assertEqual(summary["usb_rail_collapse_count"], 0)

    def test_missing_readings_never_fabricated_or_false_tripped(self) -> None:
        monitor = SafetyMonitor()
        ev = monitor.evaluate(battery={}, usb={}, max_temp_c=None)
        self.assertFalse(ev.tripped)
        self.assertIsNone(ev.voltage_mv)
        self.assertIsNone(ev.battery_temp_c)
        self.assertIsNone(ev.soc_temp_c)
        self.assertIsNone(ev.battery_health)
        self.assertIsNone(ev.usb_online)
        self.assertIsNone(ev.usb_voltage_mv)
        self.assertIsNone(monitor.summary()["min_voltage_mv"])
        self.assertIsNone(monitor.summary()["max_dv_drop_mv"])

    def test_undervoltage_floor_trip(self) -> None:
        monitor = SafetyMonitor(SafetyThresholds(voltage_floor_mv=3450.0))
        ok_ev = monitor.evaluate(battery={"voltage_mv": 3451.0})
        self.assertFalse(ok_ev.tripped)

        trip_ev = monitor.evaluate(battery={"voltage_mv": 3450.0})
        self.assertTrue(trip_ev.tripped)
        self.assertIn(REASON_UNDERVOLTAGE, trip_ev.reasons)
        self.assertTrue(trip_ev.brownout_tripped)
        self.assertEqual(monitor.summary()["brownout_event_count"], 1)
        self.assertEqual(monitor.summary()["min_voltage_mv"], 3450.0)

    def test_consecutive_dv_dt_sag_trip_and_reset(self) -> None:
        monitor = SafetyMonitor(
            SafetyThresholds(
                voltage_floor_mv=3200.0,
                voltage_sag_delta_mv=250.0,
                voltage_sag_samples=2,
            )
        )
        # Baseline sample
        ev0 = monitor.evaluate(battery={"voltage_mv": 4100.0})
        self.assertFalse(ev0.tripped)
        self.assertEqual(ev0.consecutive_sag_samples, 0)

        # First drop of 260 mV -> not yet 2 consecutive drops
        ev1 = monitor.evaluate(battery={"voltage_mv": 3840.0})
        self.assertFalse(ev1.tripped)
        self.assertEqual(ev1.dv_drop_mv, 260.0)
        self.assertEqual(ev1.consecutive_sag_samples, 1)

        # Recovery resets streak
        ev2 = monitor.evaluate(battery={"voltage_mv": 3950.0})
        self.assertFalse(ev2.tripped)
        self.assertEqual(ev2.consecutive_sag_samples, 0)

        # Two consecutive drops of >= 250 mV -> trips on second
        ev3 = monitor.evaluate(battery={"voltage_mv": 3700.0})
        self.assertFalse(ev3.tripped)
        self.assertEqual(ev3.consecutive_sag_samples, 1)

        ev4 = monitor.evaluate(battery={"voltage_mv": 3400.0})
        self.assertTrue(ev4.tripped)
        self.assertIn(REASON_VOLTAGE_SAG, ev4.reasons)
        self.assertEqual(ev4.consecutive_sag_samples, 2)
        self.assertEqual(monitor.summary()["max_dv_drop_mv"], 300.0)
        self.assertEqual(monitor.summary()["brownout_event_count"], 1)

        # Missing sample resets history so gap does not fabricate a drop
        ev5 = monitor.evaluate(battery={"voltage_mv": None})
        self.assertFalse(ev5.tripped)
        self.assertEqual(ev5.consecutive_sag_samples, 0)
        ev6 = monitor.evaluate(battery={"voltage_mv": 3300.0})
        self.assertFalse(ev6.tripped)
        self.assertIsNone(ev6.dv_drop_mv)

    def test_usb_rail_collapse_modes(self) -> None:
        # Untethered (present=0, online=0) should NOT trip
        m_untethered = SafetyMonitor()
        ev = m_untethered.evaluate(usb={"online": "0", "present": "0"})
        self.assertFalse(ev.tripped)

        # Mode A: online drops from 1 -> 0
        m_drop = SafetyMonitor()
        self.assertFalse(m_drop.evaluate(usb={"online": "1", "present": "1"}).tripped)
        ev_drop = m_drop.evaluate(usb={"online": "0", "present": "0"})
        self.assertTrue(ev_drop.tripped)
        self.assertIn(REASON_USB_RAIL_COLLAPSE, ev_drop.reasons)
        self.assertEqual(ev_drop.details[REASON_USB_RAIL_COLLAPSE]["cause"], "online_dropped")

        # Mode B: present=1 but online=0
        m_present = SafetyMonitor()
        ev_present = m_present.evaluate(usb={"online": "0", "present": "1"})
        self.assertTrue(ev_present.tripped)
        self.assertIn(REASON_USB_RAIL_COLLAPSE, ev_present.reasons)
        self.assertEqual(
            ev_present.details[REASON_USB_RAIL_COLLAPSE]["cause"],
            "present_but_offline",
        )

        # Mode C: USB VBUS undervoltage while online
        m_vbus = SafetyMonitor(SafetyThresholds(usb_voltage_floor_mv=4400.0))
        ev_vbus = m_vbus.evaluate(
            usb={"online": "1", "present": "1", "voltage_now": "4200000"}
        )
        self.assertTrue(ev_vbus.tripped)
        self.assertIn(REASON_USB_RAIL_COLLAPSE, ev_vbus.reasons)
        self.assertEqual(
            ev_vbus.details[REASON_USB_RAIL_COLLAPSE]["cause"],
            "vbus_undervoltage",
        )
        self.assertEqual(m_vbus.summary()["usb_rail_collapse_count"], 1)
        self.assertEqual(m_vbus.summary()["brownout_event_count"], 1)

    def test_battery_health_faults(self) -> None:
        monitor = SafetyMonitor()
        self.assertFalse(monitor.evaluate(battery={"health": "Good"}).tripped)
        self.assertFalse(monitor.evaluate(battery={"health": None}).tripped)

        for token in ("Overheat", "Dead", "Over voltage", "Unspec failure", "Cold"):
            ev = monitor.evaluate(battery={"health": token})
            self.assertTrue(ev.tripped, f"Expected health={token!r} to trip")
            self.assertIn(REASON_BATTERY_HEALTH_FAULT, ev.reasons)
            self.assertTrue(ev.battery_fault_tripped)

    def test_thermal_trips_battery_and_soc(self) -> None:
        monitor = SafetyMonitor(
            SafetyThresholds(battery_temp_max_c=45.0, soc_temp_max_c=75.0)
        )
        ev_bat = monitor.evaluate(battery={"temp": "455"}, max_temp_c=50.0)
        self.assertTrue(ev_bat.tripped)
        self.assertIn(REASON_BATTERY_OVERTEMP, ev_bat.reasons)
        self.assertTrue(ev_bat.thermal_tripped)
        self.assertTrue(ev_bat.battery_fault_tripped)

        ev_soc = monitor.evaluate(battery={"temp": "315"}, max_temp_c=76.2)
        self.assertTrue(ev_soc.tripped)
        self.assertIn(REASON_SOC_OVERTEMP, ev_soc.reasons)
        self.assertTrue(ev_soc.thermal_tripped)
        self.assertFalse(ev_soc.battery_fault_tripped)


class TestProbeSafetyIntegration(unittest.TestCase):
    def test_read_battery_and_usb_and_sample_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                voltage_now="4050000",
                bat_temp="325",
                health="Good",
                usb_online="1",
                usb_voltage_now="5020000",
            )
            bat = read_battery_telemetry(str(sys_root))
            self.assertEqual(bat["health"], "Good")
            self.assertEqual(bat["voltage_mv"], 4050.0)
            self.assertEqual(bat["battery_temp_c"], 32.5)
            self.assertEqual(bat["capacity_pct"], 65)

            usb = read_usb_telemetry(str(sys_root))
            for attr in USB_TELEMETRY_ATTRS:
                self.assertIn(attr, usb)
            self.assertEqual(usb["online"], "1")
            self.assertEqual(usb["voltage_mv"], 5020.0)

            snap = sample_telemetry(str(sys_root))
            self.assertIn("usb", snap)
            self.assertEqual(snap["usb"]["online"], "1")
            self.assertEqual(snap["battery"]["health"], "Good")
            self.assertEqual(snap["battery"]["voltage_mv"], 4050.0)
            self.assertEqual(snap["battery"]["battery_temp_c"], 32.5)

    def test_run_benchmark_reports_brownout_and_usb_collapse_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                voltage_now="4100000",
                usb_online="1",
                usb_present="1",
                usb_voltage_now="5000000",
            )
            log_path = os.path.join(tmp, "bench.jsonl")
            step = {"i": 0}
            # Sequence of voltage + USB states across 3 samples
            states = [
                ("3800000", "1", "5000000"),  # drop 300 mV
                ("3400000", "0", "4100000"),  # drop 400 mV + undervoltage + usb drop
            ]

            def _sleep(_dt: float) -> None:
                idx = step["i"]
                if idx < len(states):
                    v, online, uv = states[idx]
                    _write_node(
                        sys_root / "class/power_supply/battery/voltage_now",
                        f"{v}\n",
                        0o444,
                    )
                    _write_node(
                        sys_root / "class/power_supply/usb/online",
                        f"{online}\n",
                        0o444,
                    )
                    _write_node(
                        sys_root / "class/power_supply/usb/voltage_now",
                        f"{uv}\n",
                        0o444,
                    )
                step["i"] += 1

            now = {"t": 0.0}

            def _mono() -> float:
                now["t"] += 0.1
                return now["t"]

            bench = run_benchmark(
                duration_seconds=10.0,
                interval_seconds=0.1,
                sys_root=str(sys_root),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                sleep_fn=_sleep,
                monotonic_fn=_mono,
                max_samples=3,
            )
            self.assertEqual(bench["status"], STATUS_OK)
            self.assertEqual(bench["samples"], 3)
            self.assertEqual(bench["min_voltage_mv"], 3400.0)
            self.assertEqual(bench["max_dv_drop_mv"], 400.0)
            self.assertEqual(bench["usb_rail_collapse_count"], 1)
            self.assertEqual(bench["brownout_event_count"], 1)

            records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(records), 3)
            self.assertTrue(records[-1]["safety"]["tripped"])
            self.assertIn(REASON_UNDERVOLTAGE, records[-1]["safety"]["reasons"])
            self.assertIn(REASON_VOLTAGE_SAG, records[-1]["safety"]["reasons"])
            self.assertIn(REASON_USB_RAIL_COLLAPSE, records[-1]["safety"]["reasons"])


class TestProfileSessionSafetyTrips(unittest.TestCase):
    def _run_trip_scenario(
        self,
        *,
        sysfs_kwargs: Dict[str, str],
        expected_reason: str,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(Path(tmp) / "sys", **sysfs_kwargs)
            out_dir = os.path.join(tmp, "out")
            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=10.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run(duration_seconds=5.0)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertTrue(res["safety_tripped"])
            self.assertEqual(res["reason"], f"safety_trip:{expected_reason}")
            self.assertEqual(res["safety_trip"]["reason"], expected_reason)
            self.assertIn(expected_reason, res["safety_trip"]["reasons"])
            self.assertEqual(
                res["restore"]["trigger"], f"safety_trip:{expected_reason}"
            )
            self.assertEqual(res["restore"]["error_count"], 0)

            # Verify CPU and GPU governors were rolled back to baseline immediately
            cpu0_gov = (
                sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            ).read_text(encoding="utf-8").strip()
            gpu_gov = (
                sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(cpu0_gov, "interactive")
            self.assertEqual(gpu_gov, "msm-adreno-tz")

            # Verify safety_trip JSONL record was written
            log_lines = [
                json.loads(line)
                for line in Path(res["log_path"])
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            trip_events = [r for r in log_lines if r.get("event") == "safety_trip"]
            self.assertEqual(len(trip_events), 1)
            self.assertEqual(trip_events[0]["reason"], expected_reason)
            self.assertEqual(
                trip_events[0]["trigger"], f"safety_trip:{expected_reason}"
            )

    def test_profile_rolls_back_on_undervoltage(self) -> None:
        self._run_trip_scenario(
            sysfs_kwargs={"voltage_now": "3400000"},
            expected_reason=REASON_UNDERVOLTAGE,
        )

    def test_profile_rolls_back_on_usb_rail_collapse(self) -> None:
        self._run_trip_scenario(
            sysfs_kwargs={"usb_online": "0", "usb_present": "1"},
            expected_reason=REASON_USB_RAIL_COLLAPSE,
        )

    def test_profile_rolls_back_on_battery_health_fault(self) -> None:
        self._run_trip_scenario(
            sysfs_kwargs={"health": "Overheat"},
            expected_reason=REASON_BATTERY_HEALTH_FAULT,
        )

    def test_profile_rolls_back_on_battery_overtemp(self) -> None:
        self._run_trip_scenario(
            sysfs_kwargs={"bat_temp": "465"},
            expected_reason=REASON_BATTERY_OVERTEMP,
        )

    def test_profile_rolls_back_on_soc_overtemp(self) -> None:
        self._run_trip_scenario(
            sysfs_kwargs={"soc_temp_deci": "780"},
            expected_reason=REASON_SOC_OVERTEMP,
        )

    def test_profile_rolls_back_on_consecutive_voltage_sag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                voltage_now="4100000",
            )
            out_dir = os.path.join(tmp, "out")
            # 1st read is baseline_telemetry; next 3 are loop samples (4100 -> 3800 -> 3500 mV)
            voltages = iter(["4100000", "4100000", "3800000", "3500000"])
            orig_sample = sample_telemetry

            def _stepping_sample(sys_root: str = "/sys") -> Dict[str, object]:
                next_v = next(voltages, "3500000")
                _write_node(
                    Path(sys_root) / "class/power_supply/battery/voltage_now",
                    f"{next_v}\n",
                    0o444,
                )
                return orig_sample(sys_root=sys_root)

            from unittest import mock

            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=10.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.profiles.sample_telemetry",
                side_effect=_stepping_sample,
            ):
                res = session.run(duration_seconds=5.0)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertTrue(res["safety_tripped"])
            self.assertEqual(res["reason"], f"safety_trip:{REASON_VOLTAGE_SAG}")
            self.assertEqual(res["safety_trip"]["reason"], REASON_VOLTAGE_SAG)
            self.assertEqual(
                res["restore"]["trigger"], f"safety_trip:{REASON_VOLTAGE_SAG}"
            )
            cpu0_gov = (
                sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(cpu0_gov, "interactive")


class TestBatteryGuardSafetyOverrides(unittest.TestCase):
    def test_voltage_sag_overrides_paused_charging_when_usb_online(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Capacity 85% -> hysteresis wants "paused", currently paused (0),
            # USB is online, battery voltage is below floor (3400 mV)
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                capacity="85",
                voltage_now="3400000",
                usb_online="1",
                usb_present="1",
                pmic_value="0",
            )
            guard_state = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=os.path.join(tmp, "out"),
                guard_state_path=guard_state,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["final_mode"], "charging")
            self.assertEqual(len(res["safety_overrides"]), 1)
            self.assertEqual(res["safety_overrides"][0]["reason"], REASON_UNDERVOLTAGE)

            # PMIC charging_enabled must be forced to "1"
            pmic_val = (
                sys_root / "class/power_supply/battery/charging_enabled"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(pmic_val, "1")

            # guard.state must keep <state_token> <capacity> <unix_ts> format
            parts = Path(guard_state).read_text(encoding="utf-8").strip().split()
            self.assertEqual(len(parts), 3)
            self.assertEqual(parts[0], "charging")
            self.assertEqual(parts[1], "85")
            self.assertTrue(parts[2].isdigit())

    def test_voltage_sag_does_not_override_when_usb_offline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                capacity="85",
                voltage_now="3400000",
                usb_online="0",
                usb_present="0",
                pmic_value="0",
            )
            guard_state = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=os.path.join(tmp, "out"),
                guard_state_path=guard_state,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["final_mode"], "paused")
            self.assertEqual(res["safety_overrides"], [])

    def test_battery_overtemp_forces_paused_even_below_low_pct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Capacity 25% -> hysteresis wants "charging", but battery temp is 47.0 C
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                capacity="25",
                voltage_now="3400000",  # even with low voltage, overtemp must pause
                bat_temp="470",
                usb_online="1",
                pmic_value="1",
            )
            guard_state = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=os.path.join(tmp, "out"),
                guard_state_path=guard_state,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["final_mode"], "paused")
            self.assertEqual(
                res["safety_overrides"][0]["reason"], REASON_BATTERY_OVERTEMP
            )
            pmic_val = (
                sys_root / "class/power_supply/battery/charging_enabled"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(pmic_val, "0")
            parts = Path(guard_state).read_text(encoding="utf-8").strip().split()
            self.assertEqual(len(parts), 3)
            self.assertEqual(parts[0], "paused")
            self.assertEqual(parts[1], "25")

    def test_battery_health_fault_forces_paused_even_below_low_pct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                capacity="20",
                health="Overheat",
                usb_online="1",
                pmic_value="1",
            )
            guard_state = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=os.path.join(tmp, "out"),
                guard_state_path=guard_state,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["final_mode"], "paused")
            self.assertEqual(
                res["safety_overrides"][0]["reason"], REASON_BATTERY_HEALTH_FAULT
            )
            pmic_val = (
                sys_root / "class/power_supply/battery/charging_enabled"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(pmic_val, "0")

    def test_consecutive_voltage_sag_overrides_paused_charging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_sysfs(
                Path(tmp) / "sys",
                capacity="85",
                voltage_now="4100000",
                usb_online="1",
                usb_present="1",
                pmic_value="0",
            )
            guard_state = os.path.join(tmp, "guard.state")
            voltages = iter(["4100000", "3800000", "3500000"])
            orig_read = read_battery_telemetry

            def _stepping_read(sys_root: str = "/sys") -> Dict[str, object]:
                next_v = next(voltages, "3500000")
                _write_node(
                    Path(sys_root) / "class/power_supply/battery/voltage_now",
                    f"{next_v}\n",
                    0o444,
                )
                return orig_read(sys_root=sys_root)

            from unittest import mock

            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=os.path.join(tmp, "out"),
                guard_state_path=guard_state,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=_stepping_read,
            ):
                res = guard.run(max_cycles=3, restore_on_exit=False)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["cycles"], 3)
            self.assertEqual(res["final_mode"], "charging")
            self.assertEqual(len(res["safety_overrides"]), 1)
            self.assertEqual(
                res["safety_overrides"][0]["reason"], REASON_VOLTAGE_SAG
            )
            pmic_val = (
                sys_root / "class/power_supply/battery/charging_enabled"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(pmic_val, "1")


if __name__ == "__main__":
    unittest.main()
