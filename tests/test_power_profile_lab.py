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
from deck.lab.power_profile.io_utils import SingleInstanceLock, check_sysfs_available
from deck import deck_server
from deck.lab.power_profile.probe import (
    read_battery_telemetry,
    read_thermal_zones,
    read_zram_stats,
    run_benchmark,
    run_capability_probe,
    sample_telemetry,
)
from deck.lab.power_profile.profiles import (
    PowerProfileSession,
    _choose_max_freq,
    evaluate_thermal_hysteresis,
)


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        os.chmod(path, 0o644)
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
    _write_node(tz4 / "temp", "130000\n", 0o444)  # > 125 -> must be filtered out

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

    def test_thermal_sensor_reports_92c_with_alert_in_probe_and_deck_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            # Replace thermal zones with boundary & 92.0 C overheat readings
            tz_hot = sys_root / "class" / "thermal" / "thermal_zone0"
            _write_node(tz_hot / "type", "tsens_tz_sensor0\n", 0o444)
            _write_node(tz_hot / "temp", "920\n", 0o444)  # 92.0 C -> valid + alert

            tz_warn = sys_root / "class" / "thermal" / "thermal_zone1"
            _write_node(tz_warn / "type", "xo_therm\n", 0o444)
            _write_node(tz_warn / "temp", "89\n", 0o444)  # 89.0 C -> valid, no alert

            tz_ceil = sys_root / "class" / "thermal" / "thermal_zone3"
            _write_node(tz_ceil / "type", "bms\n", 0o444)
            _write_node(tz_ceil / "temp", "125000\n", 0o444)  # 125.0 C -> valid + alert

            tz_over = sys_root / "class" / "thermal" / "thermal_zone4"
            _write_node(tz_over / "type", "pm8953_tz\n", 0o444)
            _write_node(tz_over / "temp", "126000\n", 0o444)  # 126.0 C -> filtered out

            # probe.py: read_thermal_zones & sample_telemetry
            probe_zones = {z["zone"]: z for z in read_thermal_zones(str(sys_root))}
            self.assertIn("tsens_tz_sensor0", probe_zones)
            self.assertEqual(probe_zones["tsens_tz_sensor0"]["c"], 92.0)
            self.assertTrue(probe_zones["tsens_tz_sensor0"]["thermal_alert"])
            self.assertEqual(probe_zones["xo_therm"]["c"], 89.0)
            self.assertFalse(probe_zones["xo_therm"]["thermal_alert"])
            self.assertEqual(probe_zones["bms"]["c"], 125.0)
            self.assertTrue(probe_zones["bms"]["thermal_alert"])
            self.assertNotIn("pm8953_tz", probe_zones)

            snap = sample_telemetry(sys_root=str(sys_root))
            self.assertIsNotNone(snap["max_temp_c"])
            self.assertEqual(snap["max_temp_c"], 125.0)
            self.assertTrue(snap["thermal_alert"])

            # deck_server.py: thermal_zones parity
            server_zones = {
                z["zone"]: z for z in deck_server.thermal_zones(sys_root=str(sys_root))
            }
            self.assertIn("tsens_tz_sensor0", server_zones)
            self.assertEqual(server_zones["tsens_tz_sensor0"]["c"], 92.0)
            self.assertTrue(server_zones["tsens_tz_sensor0"]["thermal_alert"])
            self.assertEqual(server_zones["xo_therm"]["c"], 89.0)
            self.assertFalse(server_zones["xo_therm"]["thermal_alert"])
            self.assertEqual(server_zones["bms"]["c"], 125.0)
            self.assertTrue(server_zones["bms"]["thermal_alert"])
            self.assertNotIn("pm8953_tz", server_zones)

            # Single-zone 92.0 C sensor must not return None for max_temp_c
            os.unlink(tz_warn / "temp")
            os.unlink(tz_ceil / "temp")
            snap_92 = sample_telemetry(sys_root=str(sys_root))
            self.assertEqual(snap_92["max_temp_c"], 92.0)
            self.assertTrue(snap_92["thermal_alert"])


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

    def test_choose_max_freq_fallback_without_available_frequencies(self) -> None:
        # Missing scaling_available_frequencies with ratio = 0.70 must clamp inside [min, max]
        chosen = _choose_max_freq(0.70, None, "2016000", "652800")
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertTrue(chosen.isdigit())
        chosen_int = int(chosen)
        self.assertGreaterEqual(chosen_int, 652800)
        self.assertLessEqual(chosen_int, 2016000)
        self.assertEqual(chosen_int, int(652800 + (2016000 - 652800) * 0.70))

        # Clamping & invalid bounds
        self.assertEqual(_choose_max_freq(-0.25, None, "2016000", "652800"), "652800")
        self.assertEqual(_choose_max_freq(0.0, "", "2016000", "652800"), "652800")
        self.assertEqual(_choose_max_freq(1.0, None, "2016000", "652800"), "2016000")
        self.assertEqual(_choose_max_freq(1.5, None, "2016000", "652800"), "2016000")
        self.assertIsNone(_choose_max_freq(0.70, None, "2016000", None))
        self.assertIsNone(_choose_max_freq(0.70, None, "652800", "2016000"))

        # End-to-end session without scaling_available_frequencies logs freq_fallback
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            for cpu in ("cpu0", "cpu4"):
                os.unlink(
                    sys_root
                    / "devices/system/cpu"
                    / cpu
                    / "cpufreq/scaling_available_frequencies"
                )
            log_path = os.path.join(tmp, "fallback.jsonl")
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run(duration_seconds=0.1)
            self.assertEqual(res["status"], STATUS_OK)
            applied_map = {
                (item["device"], item["attribute"]): item["value"]
                for item in res["applied"]
            }
            self.assertIn(("cpu0", "scaling_max_freq"), applied_map)
            capped = int(applied_map[("cpu0", "scaling_max_freq")])
            self.assertGreaterEqual(capped, 652800)
            self.assertLessEqual(capped, 2016000)

            records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            fb_events = [r for r in records if r["event"] == "freq_fallback"]
            self.assertGreaterEqual(len(fb_events), 2)
            self.assertEqual(
                fb_events[0]["reason"], "missing_scaling_available_frequencies"
            )
            self.assertEqual(fb_events[0]["cpuinfo_min_freq"], 652800)
            self.assertEqual(fb_events[0]["cpuinfo_max_freq"], 2016000)

    def test_thermal_hysteresis_step_down_and_recovery(self) -> None:
        # Pure state machine verification
        self.assertEqual(
            evaluate_thermal_hysteresis(70.0, "burst", "burst", high_temp_c=75.0, low_temp_c=65.0),
            ("burst", False),
        )
        self.assertEqual(
            evaluate_thermal_hysteresis(76.0, "burst", "burst", high_temp_c=75.0, low_temp_c=65.0),
            ("recon_low_heat", True),
        )
        # Deadband: stays in recon_low_heat until <= 65.0 C
        self.assertEqual(
            evaluate_thermal_hysteresis(70.0, "burst", "recon_low_heat", high_temp_c=75.0, low_temp_c=65.0),
            ("recon_low_heat", True),
        )
        self.assertEqual(
            evaluate_thermal_hysteresis(64.0, "burst", "recon_low_heat", high_temp_c=75.0, low_temp_c=65.0),
            ("burst", False),
        )
        self.assertEqual(
            evaluate_thermal_hysteresis(None, "burst", "recon_low_heat", high_temp_c=75.0, low_temp_c=65.0),
            ("recon_low_heat", True),
        )

        # End-to-end PowerProfileSession dynamic thermal step-down & recovery
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            tz0_temp = sys_root / "class/thermal/thermal_zone0/temp"
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            cpu0_max = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_max_freq"
            log_path = os.path.join(tmp, "thermal.jsonl")

            # Temperature trajectory driven on each write/sample via wrapper
            from deck.lab.power_profile import profiles as profiles_mod

            # Sequence: baseline(41.5), sample0(78.0 -> step down), sample1(70.0 -> hold),
            # sample2(62.0 -> recover), sample3+(62.0 -> stay recovered)
            temp_sequence = iter(["780\n", "700\n", "620\n"])
            observed_govs = []
            orig_sample = profiles_mod.sample_telemetry
            sample_idx = {"n": 0}

            def scripted_sample(sys_root: str = "/sys"):
                # Advance thermal_zone0 after the initial baseline sample
                if sample_idx["n"] > 0:
                    try:
                        os.chmod(tz0_temp, 0o644)
                        tz0_temp.write_text(next(temp_sequence), encoding="utf-8")
                    except StopIteration:
                        pass
                sample_idx["n"] += 1
                snap = orig_sample(sys_root=sys_root)
                observed_govs.append((snap["max_temp_c"], snap["cpu_governors"].get("cpu0")))
                return snap

            orig_fn = profiles_mod.sample_telemetry
            profiles_mod.sample_telemetry = scripted_sample
            try:
                session = PowerProfileSession(
                    profile="burst",
                    deadman_seconds=5.0,
                    interval_seconds=0.05,
                    thermal_high_c=75.0,
                    thermal_low_c=65.0,
                    sys_root=str(sys_root),
                    lock_path=os.path.join(tmp, "lock"),
                    snapshot_path=os.path.join(tmp, "snap.json"),
                    log_path=log_path,
                    env={ENV_OPT_IN: "1"},
                    install_signals=False,
                )
                res = session.run(duration_seconds=0.25)
            finally:
                profiles_mod.sample_telemetry = orig_fn

            self.assertEqual(res["status"], STATUS_OK)
            self.assertGreaterEqual(res["thermal_transition_count"], 2)

            records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            transitions = [
                r for r in records if r["event"] == "thermal_throttle_transition"
            ]
            self.assertEqual(len(transitions), 2)
            self.assertEqual(transitions[0]["action"], "step_down")
            self.assertEqual(transitions[0]["from_profile"], "burst")
            self.assertEqual(transitions[0]["to_profile"], "recon_low_heat")
            self.assertEqual(transitions[0]["max_temp_c"], 78.0)

            self.assertEqual(transitions[1]["action"], "recover")
            self.assertEqual(transitions[1]["from_profile"], "recon_low_heat")
            self.assertEqual(transitions[1]["to_profile"], "burst")
            self.assertEqual(transitions[1]["max_temp_c"], 62.0)

            samples = [r for r in records if r["event"] == "profile_sample"]
            # Sample at 78.0 C -> stepped down to recon_low_heat
            self.assertEqual(samples[0]["max_temp_c"], 78.0)
            self.assertEqual(samples[0]["active_profile"], "recon_low_heat")
            self.assertTrue(samples[0]["thermal_throttled"])
            # Sample at 70.0 C (deadband) -> remains in recon_low_heat
            self.assertEqual(samples[1]["max_temp_c"], 70.0)
            self.assertEqual(samples[1]["active_profile"], "recon_low_heat")
            self.assertTrue(samples[1]["thermal_throttled"])
            # Sample at 62.0 C (below low watermark) -> restored to burst
            self.assertEqual(samples[2]["max_temp_c"], 62.0)
            self.assertEqual(samples[2]["active_profile"], "burst")
            self.assertFalse(samples[2]["thermal_throttled"])

            # Original baseline restored after session exit
            self.assertEqual(cpu0_gov.read_text(encoding="utf-8").strip(), "interactive")
            self.assertEqual(cpu0_max.read_text(encoding="utf-8").strip(), "2016000")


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


if __name__ == "__main__":
    unittest.main()
