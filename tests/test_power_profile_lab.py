"""Unit and subprocess integration tests for deck/lab/power_profile/."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.power_profile import (
    ENV_OPT_IN,
    STANDBY_LOCK_CONTENTION,
    STANDBY_NO_WRITABLE_CONTROLS,
    STANDBY_NO_WRITABLE_PMIC,
    STANDBY_OPT_IN_DISABLED,
    STANDBY_SYSFS_UNAVAILABLE,
    STANDBY_UNREADABLE_TELEMETRY,
    STANDBY_WRITE_ERROR,
    STATUS_OK,
    STATUS_STANDBY,
    VERIFY_MISSING,
    VERIFY_READONLY,
    VERIFY_UNVERIFIED,
    VERIFY_WRITABLE,
)
from deck.lab.power_profile.battery_guard import (
    BatteryGuard,
    evaluate_hysteresis,
    format_guard_state,
)
from deck.lab.power_profile.gates import (
    evaluate_all_gates,
    evaluate_gate_1,
    evaluate_gate_2,
    evaluate_gate_3,
)
from deck.lab.power_profile.io_utils import SingleInstanceLock, check_sysfs_available
from deck.lab.power_profile.probe import (
    read_battery_telemetry,
    read_thermal_zones,
    read_usb_telemetry,
    read_zram_stats,
    run_benchmark,
    run_capability_probe,
)
from deck.lab.power_profile.profiles import PowerProfileSession


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_synthetic_sysfs(
    root: Path,
    *,
    pmic_attr: str = "charging_enabled",
    pmic_value: str = "1",
    pmic_mode: int = 0o644,
    pmic_supply: str = "battery",
    cpu_mode: int = 0o644,
    devfreq_mode: int = 0o644,
    capacity: str = "65",
    current_now: str = "-450000",
    voltage_now: str = "4000000",
) -> Path:
    """Create a realistic synthetic TB-X704V sysfs layout under root."""
    # cpufreq for cpu0 and cpu4
    for cpu in ("cpu0", "cpu4"):
        cdir = root / "devices" / "system" / "cpu" / cpu / "cpufreq"
        _write_node(cdir / "scaling_governor", "interactive\n", cpu_mode)
        _write_node(
            cdir / "scaling_available_governors",
            "powersave interactive performance\n",
            0o444,
        )
        _write_node(cdir / "scaling_min_freq", "652800\n", cpu_mode)
        _write_node(cdir / "scaling_max_freq", "2016000\n", cpu_mode)
        _write_node(cdir / "cpuinfo_min_freq", "652800\n", 0o444)
        _write_node(cdir / "cpuinfo_max_freq", "2016000\n", 0o444)
        _write_node(
            cdir / "scaling_available_frequencies",
            "652800 1036800 1401600 1689600 2016000\n",
            0o444,
        )

    # devfreq for Adreno 506 GPU and DDR bus
    gpu = root / "class" / "devfreq" / "1c00000.qcom,kgsl-3d0"
    _write_node(gpu / "governor", "msm-adreno-tz\n", devfreq_mode)
    _write_node(
        gpu / "available_governors",
        "powersave performance simple_ondemand msm-adreno-tz\n",
        0o444,
    )
    _write_node(gpu / "min_freq", "133330000\n", devfreq_mode)
    _write_node(gpu / "max_freq", "650000000\n", devfreq_mode)
    _write_node(
        gpu / "available_frequencies",
        "133330000 216000000 320000000 400000000 510000000 650000000\n",
        0o444,
    )

    # power_supply battery & usb
    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", f"{capacity}\n", 0o444)
    _write_node(bat / "voltage_now", f"{voltage_now}\n", 0o444)
    _write_node(bat / "current_now", f"{current_now}\n", 0o444)
    _write_node(bat / "temp", "315\n", 0o444)
    _write_node(bat / "status", "Charging\n", 0o444)
    _write_node(bat / "charge_full", "7000000\n", 0o444)

    usb = root / "class" / "power_supply" / "usb"
    _write_node(usb / "online", "1\n", 0o444)
    _write_node(usb / "present", "1\n", 0o444)
    _write_node(usb / "type", "USB_DCP\n", 0o444)
    _write_node(usb / "input_current_max", "1000000\n", 0o644)

    if pmic_attr:
        target_dir = bat if pmic_supply == "battery" else usb
        _write_node(target_dir / pmic_attr, f"{pmic_value}\n", pmic_mode)

    # thermal_zone* matching deck_server.py:L309-L327 rules
    tz0 = root / "class" / "thermal" / "thermal_zone0"
    _write_node(tz0 / "type", "tsens_tz_sensor0\n", 0o444)
    _write_node(tz0 / "temp", "415\n", 0o444)  # 41.5 C

    tz1 = root / "class" / "thermal" / "thermal_zone1"
    _write_node(tz1 / "type", "xo_therm\n", 0o444)
    _write_node(tz1 / "temp", "34\n", 0o444)  # 34.0 C

    tz2 = root / "class" / "thermal" / "thermal_zone2"
    _write_node(tz2 / "type", "pa_therm0\n", 0o444)
    _write_node(tz2 / "temp", "999\n", 0o444)  # unconnected -> must be skipped

    tz3 = root / "class" / "thermal" / "thermal_zone3"
    _write_node(tz3 / "type", "bms\n", 0o444)
    _write_node(tz3 / "temp", "32500\n", 0o444)  # 32.5 C

    tz4 = root / "class" / "thermal" / "thermal_zone4"
    _write_node(tz4 / "type", "pm8953_tz\n", 0o444)
    _write_node(tz4 / "temp", "95000\n", 0o444)  # >= 90 -> must be filtered out

    # zram0/mm_stat
    zram = root / "block" / "zram0"
    _write_node(
        zram / "mm_stat",
        f"{200 << 20} {50 << 20} 1024 {64 << 20} {80 << 20}\n",
        0o444,
    )
    return root


class TestStage1ProbeAndSysfsDetection(unittest.TestCase):
    def test_opt_in_disabled_exits_standby_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            res = run_capability_probe(sys_root=str(sys_root), env={})
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_OPT_IN_DISABLED)

            # Subprocess CLI check without DECK_LAB_POWER_PROFILE=1
            env_clean = {k: v for k, v in os.environ.items() if k != ENV_OPT_IN}
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/probe.py"),
                    "--sys-root",
                    str(sys_root),
                ],
                env=env_clean,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], STATUS_STANDBY)
            self.assertEqual(payload["reason"], STANDBY_OPT_IN_DISABLED)

    def test_missing_or_unmounted_sysfs_enters_standby_zero_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Missing /sys directory
            missing = os.path.join(tmp, "no_such_sys")
            res_missing = run_capability_probe(
                sys_root=missing, env={ENV_OPT_IN: "1"}
            )
            self.assertEqual(res_missing["status"], STATUS_STANDBY)
            self.assertEqual(res_missing["reason"], STANDBY_SYSFS_UNAVAILABLE)
            self.assertIsNone(res_missing["telemetry"])
            self.assertEqual(
                res_missing["power_supply"]["pmic_controls"]["battery/charging_enabled"][
                    "verification_status"
                ],
                VERIFY_UNVERIFIED,
            )

            # 2. Empty /sys directory (typical unmounted chroot mountpoint)
            empty_sys = Path(tmp) / "empty_sys"
            empty_sys.mkdir()
            res_empty = run_capability_probe(
                sys_root=str(empty_sys), env={ENV_OPT_IN: "1"}
            )
            self.assertEqual(res_empty["status"], STATUS_STANDBY)
            self.assertEqual(res_empty["reason"], STANDBY_SYSFS_UNAVAILABLE)

            # 3. Populated dir but /proc/mounts omits sysfs mount
            pop_sys = _build_synthetic_sysfs(Path(tmp) / "pop_sys")
            proc_dir = Path(tmp) / "proc"
            proc_dir.mkdir()
            (proc_dir / "mounts").write_text(
                "proc /proc proc rw,relatime 0 0\n", encoding="utf-8"
            )
            status = check_sysfs_available(
                sys_root=str(pop_sys), proc_root=str(proc_dir)
            )
            self.assertFalse(status["available"])
            self.assertEqual(status["reason"], "sysfs_not_in_proc_mounts")

    def test_capability_probe_inventory_and_deck_server_scaling_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_mode=0o644,
                devfreq_mode=0o444,  # read-only devfreq to test classification
            )
            manifest_path = os.path.join(tmp, "manifest.json")
            res = run_capability_probe(
                sys_root=str(sys_root),
                env={ENV_OPT_IN: "1"},
                manifest_out=manifest_path,
            )
            self.assertEqual(res["status"], STATUS_OK)
            self.assertTrue(os.path.isfile(manifest_path))
            self.assertEqual(res["cpufreq"]["cpu_count"], 2)
            self.assertEqual(len(res["cpufreq"]["writable_governor_paths"]), 2)

            # devfreq present but read-only (0o444 -> not write_eligible even as root)
            gpu_gov = res["devfreq"]["devices"]["1c00000.qcom,kgsl-3d0"]["attributes"][
                "governor"
            ]
            self.assertEqual(gpu_gov["verification_status"], VERIFY_READONLY)
            self.assertFalse(gpu_gov["write_eligible"])
            self.assertEqual(gpu_gov["mode_octal"], "0o444")

            # PMIC control classification
            pmic = res["power_supply"]["pmic_controls"]
            self.assertEqual(
                pmic["battery/charging_enabled"]["verification_status"], VERIFY_WRITABLE
            )
            self.assertEqual(
                pmic["battery/input_suspend"]["verification_status"], VERIFY_MISSING
            )
            self.assertEqual(
                pmic["battery/constant_charge_current_max"]["verification_status"],
                VERIFY_MISSING,
            )

            # Thermal zone scaling parity with deck/deck_server.py:L309-L327
            zones = {z["zone"]: z["c"] for z in read_thermal_zones(str(sys_root))}
            self.assertEqual(
                zones,
                {
                    "tsens_tz_sensor0": 41.5,
                    "xo_therm": 34.0,
                    "bms": 32.5,
                },
            )
            self.assertNotIn("pa_therm0", zones)
            self.assertNotIn("pm8953_tz", zones)

            # zram0/mm_stat parity with deck/deck_server.py:L329-L334
            zram = read_zram_stats(str(sys_root))
            self.assertIsNotNone(zram)
            assert zram is not None
            self.assertEqual(zram["orig_mb"], 200)
            self.assertEqual(zram["compr_mb"], 50)
            self.assertEqual(zram["used_mb"], 64)

            # Battery mW parity: (-450000 * 4000000) / 1e9 == -1800 mW
            bat = read_battery_telemetry(str(sys_root))
            self.assertEqual(bat["mW"], -1800)
            self.assertEqual(bat["temp_c"], 31.5)

    def test_read_battery_temp_c_and_usb_telemetry_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")

            # Valid battery temp (315 -> 31.5 C) and USB online/present
            bat = read_battery_telemetry(str(sys_root))
            self.assertEqual(bat["temp_c"], 31.5)
            usb = read_usb_telemetry(str(sys_root))
            self.assertEqual(usb["online_int"], 1)
            self.assertEqual(usb["present_int"], 1)
            self.assertTrue(usb["usb_online"])
            self.assertFalse(usb["usb_offline"])

            # Non-numeric temp -> None (ZERO-MOCK)
            temp_path = sys_root / "class/power_supply/battery/temp"
            os.chmod(temp_path, 0o644)
            temp_path.write_text("not_a_number\n", encoding="utf-8")
            self.assertIsNone(read_battery_telemetry(str(sys_root))["temp_c"])

            # Missing temp -> None
            os.unlink(temp_path)
            self.assertIsNone(read_battery_telemetry(str(sys_root))["temp_c"])

            # USB confirmed offline (online=0, present=0)
            online_path = sys_root / "class/power_supply/usb/online"
            present_path = sys_root / "class/power_supply/usb/present"
            os.chmod(online_path, 0o644)
            os.chmod(present_path, 0o644)
            online_path.write_text("0\n", encoding="utf-8")
            present_path.write_text("0\n", encoding="utf-8")
            usb_off = read_usb_telemetry(str(sys_root))
            self.assertEqual(usb_off["online_int"], 0)
            self.assertEqual(usb_off["present_int"], 0)
            self.assertFalse(usb_off["usb_online"])
            self.assertTrue(usb_off["usb_offline"])

            # Missing USB nodes -> None, usb_offline=False (never fabricates)
            os.unlink(online_path)
            os.unlink(present_path)
            usb_missing = read_usb_telemetry(str(sys_root))
            self.assertIsNone(usb_missing["online_int"])
            self.assertIsNone(usb_missing["present_int"])
            self.assertIsNone(usb_missing["usb_online"])
            self.assertFalse(usb_missing["usb_offline"])

    def test_benchmark_logs_real_mw_and_never_fabricates_missing_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                current_now="500000",
                voltage_now="3900000",
            )
            log_path = os.path.join(tmp, "bench.jsonl")
            bench = run_benchmark(
                duration_seconds=0.2,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                max_samples=3,
            )
            self.assertEqual(bench["status"], STATUS_OK)
            self.assertEqual(bench["samples"], 3)
            self.assertEqual(bench["mw_stats"]["mean"], 1950.0)
            lines = Path(log_path).read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 3)

            # Remove current_now -> mW must be None (ZERO-MOCK)
            os.unlink(sys_root / "class" / "power_supply" / "battery" / "current_now")
            log_missing = os.path.join(tmp, "bench_missing.jsonl")
            bench2 = run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=log_missing,
                env={ENV_OPT_IN: "1"},
                max_samples=2,
            )
            self.assertEqual(bench2["valid_mw_samples"], 0)
            self.assertIsNone(bench2["mw_stats"]["mean"])


class TestStage2PowerProfiles(unittest.TestCase):
    def test_apply_recon_low_heat_and_restore_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            snap_path = os.path.join(tmp, "snapshot.json")
            log_path = os.path.join(tmp, "profile.jsonl")
            lock_path = os.path.join(tmp, "lock")

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run(duration_seconds=0.12)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertGreater(res["applied_count"], 0)
            self.assertTrue(os.path.isfile(snap_path))

            # Verify baseline was restored after session exit
            cpu0_gov = (
                sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            ).read_text(encoding="utf-8").strip()
            cpu0_max = (
                sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_max_freq"
            ).read_text(encoding="utf-8").strip()
            gpu_gov = (
                sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            ).read_text(encoding="utf-8").strip()
            self.assertEqual(cpu0_gov, "interactive")
            self.assertEqual(cpu0_max, "2016000")
            self.assertEqual(gpu_gov, "msm-adreno-tz")

            # Verify log contains profile_applied, profile_sample, and baseline_restored
            events = [
                json.loads(line)["event"]
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            self.assertIn("profile_applied", events)
            self.assertIn("profile_sample", events)
            self.assertIn("baseline_restored", events)

            # Verify applied values during session were powersave
            applied_map = {
                (item["device"], item["attribute"]): item["value"]
                for item in res["applied"]
            }
            self.assertEqual(applied_map[("cpu0", "scaling_governor")], "powersave")
            self.assertEqual(
                applied_map[("1c00000.qcom,kgsl-3d0", "governor")], "powersave"
            )

    def test_deadman_timeout_restores_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=0.25,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run()
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "deadman_timeout")
            self.assertEqual(
                (sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor")
                .read_text(encoding="utf-8")
                .strip(),
                "interactive",
            )

    def test_sigterm_subprocess_restores_governors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"

            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "recon_low_heat",
                    "--deadman-seconds",
                    "30",
                    "--interval",
                    "0.1",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    os.path.join(tmp, "lock"),
                    "--snapshot-path",
                    os.path.join(tmp, "snap.json"),
                    "--log-path",
                    os.path.join(tmp, "log.jsonl"),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # Wait until profile is applied
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if cpu0_gov.read_text(encoding="utf-8").strip() == "powersave":
                        break
                    time.sleep(0.05)
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "powersave"
                )
                self.assertEqual(
                    gpu_gov.read_text(encoding="utf-8").strip(), "powersave"
                )

                proc.send_signal(signal.SIGTERM)
                stdout, _ = proc.communicate(timeout=5.0)
                self.assertEqual(proc.returncode, 0)
                payload = json.loads(stdout)
                self.assertEqual(payload["reason"], "signal_SIGTERM")
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "interactive"
                )
                self.assertEqual(
                    gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_write_error_rolls_back_and_degrades_to_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            calls = []

            def flaky_write(path: str, value: str):
                calls.append((path, value))
                if len(calls) == 2:
                    return False, "PermissionError: simulated write failure"
                Path(path).write_text(value, encoding="utf-8")
                return True, None

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=flaky_write,
                install_signals=False,
            )
            res = session.run(duration_seconds=0.1)
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_WRITE_ERROR)
            # First written node must be restored back to interactive
            self.assertEqual(
                (sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor")
                .read_text(encoding="utf-8")
                .strip(),
                "interactive",
            )

    def test_lock_contention_and_no_writable_controls_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            lock_path = os.path.join(tmp, "shared.lock")
            with SingleInstanceLock(lock_path):
                session = PowerProfileSession(
                    profile="balanced",
                    deadman_seconds=5.0,
                    sys_root=str(sys_root),
                    lock_path=lock_path,
                    snapshot_path=os.path.join(tmp, "snap.json"),
                    log_path=os.path.join(tmp, "log.jsonl"),
                    env={ENV_OPT_IN: "1"},
                    install_signals=False,
                )
                res = session.run(duration_seconds=0.1)
                self.assertEqual(res["status"], STATUS_STANDBY)
                self.assertEqual(res["reason"], STANDBY_LOCK_CONTENTION)

            # All read-only controls -> STANDBY_NO_WRITABLE_CONTROLS
            ro_sys = _build_synthetic_sysfs(
                Path(tmp) / "ro_sys", cpu_mode=0o444, devfreq_mode=0o444
            )
            session_ro = PowerProfileSession(
                profile="balanced",
                deadman_seconds=5.0,
                sys_root=str(ro_sys),
                lock_path=os.path.join(tmp, "ro.lock"),
                snapshot_path=os.path.join(tmp, "ro_snap.json"),
                log_path=os.path.join(tmp, "ro_log.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_ro = session_ro.run(duration_seconds=0.1)
            self.assertEqual(res_ro["status"], STATUS_STANDBY)
            self.assertEqual(res_ro["reason"], STANDBY_NO_WRITABLE_CONTROLS)


class TestBatteryGuard(unittest.TestCase):
    def test_hysteresis_state_machine(self) -> None:
        self.assertEqual(evaluate_hysteresis(80, "charging"), "paused")
        self.assertEqual(evaluate_hysteresis(85, "charging"), "paused")
        self.assertEqual(evaluate_hysteresis(79, "paused"), "paused")
        self.assertEqual(evaluate_hysteresis(41, "paused"), "paused")
        self.assertEqual(evaluate_hysteresis(40, "paused"), "charging")
        self.assertEqual(evaluate_hysteresis(35, "paused"), "charging")
        self.assertEqual(evaluate_hysteresis(55, "charging"), "charging")

    def test_guard_state_format_matches_deck_server_parser(self) -> None:
        raw = format_guard_state("paused", 82, ts=1700000000)
        # Matches deck/deck_server.py:L343 -> f.read().split()[0]
        self.assertEqual(raw.split()[0], "paused")
        self.assertEqual(raw.split()[1], "82")
        self.assertEqual(raw.split()[2], "1700000000")

    def test_guard_enforces_ceiling_across_all_pmic_control_types(self) -> None:
        cases = [
            ("charging_enabled", "battery", "1", "0", "1"),
            ("input_suspend", "battery", "0", "1", "0"),
            ("input_suspend", "usb", "0", "1", "0"),
            ("constant_charge_current_max", "battery", "2000000", "0", "2000000"),
        ]
        for attr, supply, init_val, expected_pause, expected_charge in cases:
            with self.subTest(pmic=f"{supply}/{attr}"):
                with tempfile.TemporaryDirectory() as tmp:
                    sys_root = _build_synthetic_sysfs(
                        Path(tmp) / "sys",
                        pmic_attr=attr,
                        pmic_supply=supply,
                        pmic_value=init_val,
                        pmic_mode=0o644,
                        capacity="82",
                    )
                    state_path = os.path.join(tmp, "guard.state")
                    lock_path = os.path.join(tmp, "guard.lock")
                    log_path = os.path.join(tmp, "guard.jsonl")
                    ctrl_file = sys_root / "class" / "power_supply" / supply / attr
                    cap_file = sys_root / "class" / "power_supply" / "battery" / "capacity"

                    # 82% -> pause charging
                    guard = BatteryGuard(
                        sys_root=str(sys_root),
                        lock_path=lock_path,
                        guard_state_path=state_path,
                        log_path=log_path,
                        env={ENV_OPT_IN: "1"},
                        install_signals=False,
                    )
                    res_high = guard.run(once=True)
                    self.assertEqual(res_high["status"], STATUS_OK)
                    self.assertEqual(res_high["final_mode"], "paused")
                    self.assertEqual(
                        ctrl_file.read_text(encoding="utf-8").strip(), expected_pause
                    )
                    self.assertEqual(
                        Path(state_path).read_text(encoding="utf-8").split()[0],
                        "paused",
                    )

                    # Drop to 38% -> resume charging
                    os.chmod(cap_file, 0o644)
                    cap_file.write_text("38\n", encoding="utf-8")
                    os.chmod(cap_file, 0o444)
                    # Restore baseline before second --once only for constant_charge_current_max
                    # (in continuous mode baseline is retained in memory; here simulate continuous)
                    if attr == "constant_charge_current_max":
                        ctrl_file.write_text(init_val, encoding="utf-8")
                    res_low = guard.run(once=True)
                    self.assertEqual(res_low["status"], STATUS_OK)
                    self.assertEqual(res_low["final_mode"], "charging")
                    self.assertEqual(
                        ctrl_file.read_text(encoding="utf-8").strip(), expected_charge
                    )
                    self.assertEqual(
                        Path(state_path).read_text(encoding="utf-8").split()[0],
                        "charging",
                    )

    def test_no_writable_pmic_enters_standby_with_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_mode=0o444,  # read-only
            )
            state_path = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_NO_WRITABLE_PMIC)
            self.assertIn("checked_pmic_controls", res)
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )

    def test_continuous_guard_restores_pmic_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"

            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                    "--interval",
                    "0.1",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    os.path.join(tmp, "guard.lock"),
                    "--guard-state-path",
                    state_path,
                    "--log-path",
                    os.path.join(tmp, "guard.jsonl"),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if ctrl_file.read_text(encoding="utf-8").strip() == "0":
                        break
                    time.sleep(0.05)
                self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
                self.assertEqual(
                    Path(state_path).read_text(encoding="utf-8").split()[0], "paused"
                )

                proc.send_signal(signal.SIGTERM)
                stdout, _ = proc.communicate(timeout=5.0)
                self.assertEqual(proc.returncode, 0)
                payload = json.loads(stdout)
                self.assertEqual(payload["reason"], "signal_SIGTERM")
                # Original PMIC charging_enabled ("1") restored and guard.state -> off
                self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
                self.assertEqual(
                    Path(state_path).read_text(encoding="utf-8").split()[0], "off"
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_missing_capacity_and_lock_contention_degrade_to_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            os.unlink(sys_root / "class/power_supply/battery/capacity")
            state_path = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)

            # Lock contention
            lock_path = os.path.join(tmp, "busy.lock")
            with SingleInstanceLock(lock_path):
                guard2 = BatteryGuard(
                    sys_root=str(sys_root),
                    lock_path=lock_path,
                    guard_state_path=state_path,
                    log_path=os.path.join(tmp, "guard.jsonl"),
                    env={ENV_OPT_IN: "1"},
                    install_signals=False,
                )
                res2 = guard2.run(once=True)
                self.assertEqual(res2["status"], STATUS_STANDBY)
                self.assertEqual(res2["reason"], STANDBY_LOCK_CONTENTION)

    def test_thermal_cutoff_pause_and_recovery_hysteresis(self) -> None:
        # Above thermal cutoff overrides even low capacity (below low_pct=40)
        self.assertEqual(
            evaluate_hysteresis(
                25, "charging", temp_c=45.0, thermal_cutoff_c=45.0, thermal_recovery_c=40.0
            ),
            "paused",
        )
        # In cooldown band (40.0 < temp_c < 45.0) while thermal_cutoff_active -> stay paused
        self.assertEqual(
            evaluate_hysteresis(
                25,
                "paused",
                temp_c=42.5,
                thermal_cutoff_c=45.0,
                thermal_recovery_c=40.0,
                thermal_cutoff_active=True,
            ),
            "paused",
        )
        # At or below recovery threshold -> resume charging when capacity <= low_pct
        self.assertEqual(
            evaluate_hysteresis(
                25,
                "paused",
                temp_c=40.0,
                thermal_cutoff_c=45.0,
                thermal_recovery_c=40.0,
                thermal_cutoff_active=True,
            ),
            "charging",
        )
        # Missing temp_c (None) falls back safely to capacity-only hysteresis
        self.assertEqual(
            evaluate_hysteresis(25, "paused", temp_c=None, thermal_cutoff_active=True),
            "charging",
        )
        self.assertEqual(
            evaluate_hysteresis(85, "charging", temp_c=None),
            "paused",
        )

    def test_battery_guard_thermal_cutoff_multi_cycle_and_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="30",  # Below low_pct (40)
            )
            temp_file = sys_root / "class/power_supply/battery/temp"
            os.chmod(temp_file, 0o644)
            temp_file.write_text("460\n", encoding="utf-8")  # 46.0 C >= 45.0 C

            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "guard.jsonl")
            lock_path = os.path.join(tmp, "guard.lock")
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"

            # Sequence of temps across 3 cycles: 46.0 C (cutoff) -> 42.0 C (hold) -> 40.0 C (recover)
            temps_for_next_cycle = iter(["420\n", "400\n"])
            writes = []

            def tracking_write(path: str, value: str):
                writes.append((path, value))
                Path(path).write_text(value, encoding="utf-8")
                return True, None

            # Use a small wrapper around sleep via interval_seconds and mutate temp between cycles
            # by subclassing _stop_event.wait
            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                thermal_cutoff_c=45.0,
                thermal_recovery_c=40.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=tracking_write,
                install_signals=False,
            )

            orig_wait = guard._stop_event.wait

            def step_wait(timeout=None):
                nxt = next(temps_for_next_cycle, None)
                if nxt is not None:
                    temp_file.write_text(nxt, encoding="utf-8")
                return orig_wait(timeout=0.001)

            guard._stop_event.wait = step_wait  # type: ignore[method-assign]

            res = guard.run(max_cycles=3, restore_on_exit=False)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["cycles"], 3)
            self.assertEqual(res["final_mode"], "charging")
            self.assertFalse(res["thermal_cutoff_active"])

            ticks = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(ticks), 3)
            # Cycle 0: 46.0 C -> paused despite 30% capacity
            self.assertEqual(ticks[0]["mode"], "paused")
            self.assertEqual(ticks[0]["temp_c"], 46.0)
            self.assertTrue(ticks[0]["usb_online"])
            self.assertTrue(ticks[0]["thermal_cutoff_active"])
            # Cycle 1: 42.0 C -> still paused in thermal cooldown band
            self.assertEqual(ticks[1]["mode"], "paused")
            self.assertEqual(ticks[1]["temp_c"], 42.0)
            self.assertTrue(ticks[1]["thermal_cutoff_active"])
            # Cycle 2: 40.0 C -> recovered, resumed charging
            self.assertEqual(ticks[2]["mode"], "charging")
            self.assertEqual(ticks[2]["temp_c"], 40.0)
            self.assertFalse(ticks[2]["thermal_cutoff_active"])

            # PMIC written to "0" (paused) on cycle 0, then "1" (charging) on cycle 2
            self.assertEqual([val for _, val in writes], ["0", "1"])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")

    def test_battery_guard_untethered_usb_skips_pmic_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",  # Would normally pause if tethered
            )
            online_file = sys_root / "class/power_supply/usb/online"
            present_file = sys_root / "class/power_supply/usb/present"
            os.chmod(online_file, 0o644)
            os.chmod(present_file, 0o644)
            online_file.write_text("0\n", encoding="utf-8")
            present_file.write_text("0\n", encoding="utf-8")

            writes = []

            def spy_write(path: str, value: str):
                writes.append((path, value))
                Path(path).write_text(value, encoding="utf-8")
                return True, None

            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "guard.jsonl")
            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=spy_write,
                install_signals=False,
            )
            res = guard.run(max_cycles=2)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["final_mode"], "untethered")
            # Zero PMIC writes (including zero exit restore writes)
            self.assertEqual(writes, [])
            self.assertIsNone(res["restored_pmic"])

            # guard.state remains whitespace-delimited and parseable by deck_server.py
            state_tokens = Path(state_path).read_text(encoding="utf-8").split()
            self.assertEqual(state_tokens[0], "untethered")
            self.assertEqual(state_tokens[1], "85")
            self.assertTrue(state_tokens[2].isdigit())

            # JSONL ticks record untethered state and usb_online=False
            ticks = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(ticks), 2)
            for tick in ticks:
                self.assertEqual(tick["mode"], "untethered")
                self.assertTrue(tick["untethered"])
                self.assertTrue(tick["pmic_write_skipped"])
                self.assertFalse(tick["usb_online"])
                self.assertEqual(tick["temp_c"], 31.5)
                self.assertFalse(tick["thermal_cutoff_active"])

    def test_battery_guard_missing_temp_and_usb_falls_back_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            os.unlink(sys_root / "class/power_supply/battery/temp")
            os.unlink(sys_root / "class/power_supply/usb/online")
            os.unlink(sys_root / "class/power_supply/usb/present")

            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "guard.jsonl")
            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["final_mode"], "paused")
            tick = json.loads(Path(log_path).read_text(encoding="utf-8").splitlines()[0])
            self.assertIsNone(tick["temp_c"])
            self.assertIsNone(tick["usb_online"])
            self.assertFalse(tick["thermal_cutoff_active"])


class TestRuntimeDirMigration(unittest.TestCase):
    def test_default_out_dir_and_env_override_paths(self) -> None:
        # Default (no DECK_LAB_RUNTIME_ROOT) resolves to /data/local/lab/power_profile
        env_clean = {
            k: v for k, v in os.environ.items() if k != "DECK_LAB_RUNTIME_ROOT"
        }
        code = (
            "import json, deck.lab.power_profile as pp; "
            "print(json.dumps({"
            "'out': pp.DEFAULT_OUT_DIR, "
            "'lock': pp.DEFAULT_LOCK_PATH, "
            "'manifest': pp.DEFAULT_MANIFEST_PATH, "
            "'bench': pp.DEFAULT_BENCHMARK_LOG_PATH, "
            "'snap': pp.DEFAULT_SNAPSHOT_PATH, "
            "'prof': pp.DEFAULT_PROFILE_LOG_PATH, "
            "'guard': pp.DEFAULT_GUARD_LOG_PATH"
            "}))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env=env_clean,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        defaults = json.loads(proc.stdout)
        self.assertEqual(defaults["out"], "/data/local/lab/power_profile")
        for key, path_val in defaults.items():
            self.assertTrue(
                path_val.startswith("/data/local/lab/power_profile"),
                f"{key}={path_val!r} did not resolve under /data/local/lab/power_profile",
            )

        # DECK_LAB_RUNTIME_ROOT override propagates to all default paths
        with tempfile.TemporaryDirectory() as tmp:
            env_override = dict(env_clean)
            env_override["DECK_LAB_RUNTIME_ROOT"] = tmp
            proc2 = subprocess.run(
                [sys.executable, "-c", code],
                env=env_override,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            overridden = json.loads(proc2.stdout)
            expected_dir = os.path.join(tmp, "power_profile")
            self.assertEqual(overridden["out"], expected_dir)
            for key, path_val in overridden.items():
                self.assertTrue(
                    path_val.startswith(expected_dir),
                    f"{key}={path_val!r} did not honor DECK_LAB_RUNTIME_ROOT",
                )

    def test_default_cli_runs_create_zero_files_inside_package_dir(self) -> None:
        pkg_dir = REPO_ROOT / "deck" / "lab" / "power_profile"
        before_entries = sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*") if "__pycache__" not in p.parts)

        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys", capacity="85")
            runtime_root = Path(tmp) / "runtime_root"
            guard_state = Path(tmp) / "guard.state"

            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            env["DECK_LAB_RUNTIME_ROOT"] = str(runtime_root)

            # 1. probe.py with default log path + benchmark
            p1 = subprocess.run(
                [
                    sys.executable,
                    str(pkg_dir / "probe.py"),
                    "--sys-root",
                    str(sys_root),
                    "--benchmark-seconds",
                    "0.05",
                    "--max-samples",
                    "1",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(p1.stdout)["status"], STATUS_OK)

            # 2. profiles.py with default lock/snapshot/log paths
            p2 = subprocess.run(
                [
                    sys.executable,
                    str(pkg_dir / "profiles.py"),
                    "--profile",
                    "recon_low_heat",
                    "--deadman-seconds",
                    "2",
                    "--duration-seconds",
                    "0.05",
                    "--interval",
                    "0.05",
                    "--sys-root",
                    str(sys_root),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(p2.stdout)["status"], STATUS_OK)

            # 3. battery_guard.py with default lock/log paths
            p3 = subprocess.run(
                [
                    sys.executable,
                    str(pkg_dir / "battery_guard.py"),
                    "--once",
                    "--sys-root",
                    str(sys_root),
                    "--guard-state-path",
                    str(guard_state),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(p3.stdout)["status"], STATUS_OK)

            # Runtime artifacts landed under DECK_LAB_RUNTIME_ROOT/power_profile
            rt_dir = runtime_root / "power_profile"
            self.assertTrue((rt_dir / "baseline_benchmark.jsonl").is_file())
            self.assertTrue((rt_dir / "baseline_snapshot.json").is_file())
            self.assertTrue((rt_dir / "profile_session.jsonl").is_file())
            self.assertTrue((rt_dir / "battery_guard.jsonl").is_file())

        after_entries = sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*") if "__pycache__" not in p.parts)
        self.assertEqual(before_entries, after_entries)
        self.assertFalse((pkg_dir / "out").exists())


class TestPowerProfileGates(unittest.TestCase):
    def _run_gates_cli(self, out_dir: Path) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        return subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "deck/lab/power_profile/gates.py"),
                "--out-dir",
                str(out_dir),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_gates_pending_when_artifacts_missing_and_cli_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "empty_out"
            out_dir.mkdir()
            proc = self._run_gates_cli(out_dir)
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            self.assertFalse(report["graduation_ready"])
            statuses = [g["status"] for g in report["gates"]]
            self.assertEqual(statuses, ["PENDING", "PENDING", "PENDING", "BLOCKED"])

    def test_gates_fail_on_invalid_artifacts_and_cli_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "fail_out"
            out_dir.mkdir()

            # Gate 1 FAIL: manifest has 0 writable controls
            (out_dir / "capability_manifest.json").write_text(
                json.dumps(
                    {
                        "status": STATUS_OK,
                        "summary": {
                            "writable_cpu_governor_count": 0,
                            "writable_devfreq_control_count": 0,
                            "writable_pmic_control_count": 0,
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Gate 2 FAIL: restore had errors and no real mW/thermal telemetry
            (out_dir / "profile_session.jsonl").write_text(
                json.dumps(
                    {
                        "event": "baseline_restored",
                        "restored_count": 1,
                        "error_count": 1,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            # Gate 3 FAIL: soak exceeded RSS budget and had OOM
            (out_dir / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "FAIL",
                        "duration_nominal_sec": 300.0,
                        "peak_total_rss_mb": 420.0,
                        "new_oom_events": ["oom-killer"],
                    }
                ),
                encoding="utf-8",
            )

            proc = self._run_gates_cli(out_dir)
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            self.assertFalse(report["graduation_ready"])
            statuses = [g["status"] for g in report["gates"]]
            self.assertEqual(statuses, ["FAIL", "FAIL", "FAIL", "BLOCKED"])

    def test_gates_pass_and_graduation_ready_cli_exit_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "pass_out"
            out_dir.mkdir()

            # Generate real Gate 1 & Gate 2 artifacts from synthetic sysfs
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            run_capability_probe(
                sys_root=str(sys_root),
                env={ENV_OPT_IN: "1"},
                manifest_out=str(out_dir / "capability_manifest.json"),
            )
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=str(out_dir / "power_profile.lock"),
                snapshot_path=str(out_dir / "baseline_snapshot.json"),
                log_path=str(out_dir / "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            session.run(duration_seconds=0.08)

            # Gate 3 PASS soak report
            (out_dir / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "duration_nominal_sec": 1200.0,
                        "elapsed_sec": 1200.5,
                        "peak_total_rss_mb": 190.0,
                        "new_oom_events": [],
                    }
                ),
                encoding="utf-8",
            )

            # Verify direct API + CLI exit code 0
            direct = evaluate_all_gates(out_dir)
            self.assertTrue(direct["graduation_ready"])
            self.assertEqual(evaluate_gate_1(out_dir)["status"], "PASS")
            self.assertEqual(evaluate_gate_2(out_dir)["status"], "PASS")
            self.assertEqual(evaluate_gate_3(out_dir)["status"], "PASS")

            proc = self._run_gates_cli(out_dir)
            self.assertEqual(proc.returncode, 0)
            report = json.loads(proc.stdout)
            self.assertTrue(report["graduation_ready"])
            statuses = [g["status"] for g in report["gates"]]
            self.assertEqual(statuses, ["PASS", "PASS", "PASS", "READY"])
            g4 = report["gates"][3]
            self.assertEqual(g4["name"], "production_promotion")
            self.assertTrue(any("deck/deck_server.py" in t for t in g4["targets"]))
            self.assertTrue(any("boot/99-deck.sh" in t for t in g4["targets"]))


if __name__ == "__main__":
    unittest.main()
