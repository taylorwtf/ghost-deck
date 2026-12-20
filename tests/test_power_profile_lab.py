"""Unit and subprocess integration tests for deck/lab/power_profile/."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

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
from deck.lab.power_profile.probe import (
    read_battery_telemetry,
    read_thermal_zones,
    read_zram_stats,
    run_benchmark,
    run_capability_probe,
)
from deck.lab.power_profile.profiles import (
    PowerProfileSession,
    plan_profile_writes,
)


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
    _write_node(tz4 / "temp", "130000\n", 0o444)  # >= 125 -> must be filtered out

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

    def test_thermal_zones_90_to_125_ceiling_and_critical_flag_parity(self) -> None:
        from deck import deck_server

        with tempfile.TemporaryDirectory() as tmp:
            sys_root = Path(tmp) / "sys"
            tdir = sys_root / "class" / "thermal"
            sensors = [
                ("thermal_zone0", "tsens_tz_sensor0", "450"),      # 45.0 C -> normal
                ("thermal_zone1", "tsens_tz_sensor1", "950"),      # 95.0 C -> critical
                ("thermal_zone2", "pm8953_tz", "105000"),          # 105.0 C -> critical
                ("thermal_zone3", "xo_therm", "0"),                # 0.0 C -> filtered
                ("thermal_zone4", "bms", "-5000"),                 # -5.0 C -> filtered
                ("thermal_zone5", "case_therm", "125"),            # 125.0 C -> filtered
                ("thermal_zone6", "tsens_tz_sensor2", "1249"),     # 124.9 C -> critical
            ]
            for name, typ, temp in sensors:
                _write_node(tdir / name / "type", f"{typ}\n", 0o444)
                _write_node(tdir / name / "temp", f"{temp}\n", 0o444)

            probe_zones = {z["zone"]: z for z in read_thermal_zones(str(sys_root))}
            self.assertEqual(
                set(probe_zones.keys()),
                {"tsens_tz_sensor0", "tsens_tz_sensor1", "pm8953_tz", "tsens_tz_sensor2"},
            )
            self.assertEqual(probe_zones["tsens_tz_sensor0"]["c"], 45.0)
            self.assertFalse(probe_zones["tsens_tz_sensor0"].get("critical"))
            self.assertEqual(probe_zones["tsens_tz_sensor1"]["c"], 95.0)
            self.assertTrue(probe_zones["tsens_tz_sensor1"]["critical"])
            self.assertEqual(probe_zones["pm8953_tz"]["c"], 105.0)
            self.assertTrue(probe_zones["pm8953_tz"]["critical"])
            self.assertEqual(probe_zones["tsens_tz_sensor2"]["c"], 124.9)
            self.assertTrue(probe_zones["tsens_tz_sensor2"]["critical"])

            real_glob = deck_server.glob.glob
            with mock.patch.object(
                deck_server.glob,
                "glob",
                side_effect=lambda _pat: real_glob(str(tdir / "thermal_zone*")),
            ):
                server_zones = {z["zone"]: z for z in deck_server.thermal_zones()}

            self.assertEqual(
                set(server_zones.keys()),
                {"tsens_tz_sensor0", "tsens_tz_sensor1", "pm8953_tz", "tsens_tz_sensor2"},
            )
            self.assertEqual(server_zones["tsens_tz_sensor0"], {"zone": "tsens_tz_sensor0", "c": 45.0})
            self.assertEqual(
                server_zones["tsens_tz_sensor1"],
                {"zone": "tsens_tz_sensor1", "c": 95.0, "critical": True},
            )
            self.assertEqual(
                server_zones["pm8953_tz"],
                {"zone": "pm8953_tz", "c": 105.0, "critical": True},
            )
            self.assertEqual(
                server_zones["tsens_tz_sensor2"],
                {"zone": "tsens_tz_sensor2", "c": 124.9, "critical": True},
            )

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

    def test_plan_profile_writes_lowers_min_before_max_on_boosted_kernel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            # Simulate boosted kernel with elevated min freqs above recon_low_heat caps
            for cpu in ("cpu0", "cpu4"):
                _write_node(
                    sys_root / "devices/system/cpu" / cpu / "cpufreq/scaling_min_freq",
                    "1689600\n",
                    0o644,
                )
            _write_node(
                sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/min_freq",
                "510000000\n",
                0o644,
            )

            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            writes = plan_profile_writes("recon_low_heat", manifest)
            by_dev: dict[str, list[tuple[str, str]]] = {}
            for w in writes:
                by_dev.setdefault(w["device"], []).append((w["attribute"], w["value"]))

            for cpu in ("cpu0", "cpu4"):
                attrs = [a for a, _ in by_dev[cpu]]
                self.assertIn("scaling_min_freq", attrs)
                self.assertIn("scaling_max_freq", attrs)
                self.assertLess(
                    attrs.index("scaling_min_freq"), attrs.index("scaling_max_freq")
                )
                vals = dict(by_dev[cpu])
                self.assertEqual(vals["scaling_min_freq"], "652800")
                self.assertEqual(vals["scaling_max_freq"], "1401600")

            gpu_dev = "1c00000.qcom,kgsl-3d0"
            gpu_attrs = [a for a, _ in by_dev[gpu_dev]]
            self.assertIn("min_freq", gpu_attrs)
            self.assertIn("max_freq", gpu_attrs)
            self.assertLess(gpu_attrs.index("min_freq"), gpu_attrs.index("max_freq"))
            gpu_vals = dict(by_dev[gpu_dev])
            self.assertEqual(gpu_vals["min_freq"], "133330000")
            self.assertEqual(gpu_vals["max_freq"], "320000000")

            # Enforce kernel-like EINVAL if max < min is ever written
            def kernel_enforced_write(path: str, value: str):
                p = Path(path)
                if p.name == "scaling_max_freq":
                    cur_min = int((p.parent / "scaling_min_freq").read_text().strip())
                    if int(value) < cur_min:
                        return False, "OSError: [Errno 22] Invalid argument"
                elif p.name == "scaling_min_freq":
                    cur_max = int((p.parent / "scaling_max_freq").read_text().strip())
                    if int(value) > cur_max:
                        return False, "OSError: [Errno 22] Invalid argument"
                elif p.name == "max_freq":
                    cur_min = int((p.parent / "min_freq").read_text().strip())
                    if int(value) < cur_min:
                        return False, "OSError: [Errno 22] Invalid argument"
                elif p.name == "min_freq":
                    cur_max = int((p.parent / "max_freq").read_text().strip())
                    if int(value) > cur_max:
                        return False, "OSError: [Errno 22] Invalid argument"
                p.write_text(value, encoding="utf-8")
                return True, None

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=kernel_enforced_write,
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            # Original elevated min bounds must be restored cleanly
            self.assertEqual(
                (sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_min_freq")
                .read_text(encoding="utf-8")
                .strip(),
                "1689600",
            )
            self.assertEqual(
                (sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/min_freq")
                .read_text(encoding="utf-8")
                .strip(),
                "510000000",
            )

    def test_plan_profile_writes_clamps_to_readonly_min_freq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            for cpu in ("cpu0", "cpu4"):
                _write_node(
                    sys_root / "devices/system/cpu" / cpu / "cpufreq/scaling_min_freq",
                    "1689600\n",
                    0o444,
                )
            _write_node(
                sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/min_freq",
                "510000000\n",
                0o444,
            )

            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            writes = plan_profile_writes("recon_low_heat", manifest)
            attrs = [(w["device"], w["attribute"], w["value"]) for w in writes]
            self.assertFalse(any(a in ("scaling_min_freq", "min_freq") for _, a, _ in attrs))
            self.assertIn(("cpu0", "scaling_max_freq", "1689600"), attrs)
            self.assertIn(("cpu4", "scaling_max_freq", "1689600"), attrs)
            self.assertIn(("1c00000.qcom,kgsl-3d0", "max_freq", "510000000"), attrs)

    def test_deadman_fires_mid_apply_serializes_with_restore_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            first_write_started = threading.Event()
            release_first_write = threading.Event()
            apply_writes_seen: list[tuple[str, str]] = []
            restore_finished = threading.Event()
            post_restore_writes: list[tuple[str, str]] = []

            session_holder: list[PowerProfileSession] = []

            def synchronized_write(path: str, value: str):
                if restore_finished.is_set():
                    post_restore_writes.append((path, value))
                Path(path).write_text(value, encoding="utf-8")
                if not first_write_started.is_set():
                    apply_writes_seen.append((path, value))
                    first_write_started.set()
                    release_first_write.wait(timeout=3.0)
                return True, None

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=10.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=synchronized_write,
                install_signals=False,
            )
            session_holder.append(session)

            def trigger_deadman_mid_apply() -> None:
                self.assertTrue(first_write_started.wait(timeout=3.0))
                # Start deadman rollback while first write holds _restore_lock
                deadman_thread = threading.Thread(target=session._on_deadman)
                deadman_thread.start()
                # Wait briefly so _on_deadman sets _stop_event and blocks on _restore_lock
                deadline = time.monotonic() + 2.0
                while not session._stop_event.is_set() and time.monotonic() < deadline:
                    time.sleep(0.01)
                release_first_write.set()
                deadman_thread.join(timeout=3.0)
                restore_finished.set()

            helper = threading.Thread(target=trigger_deadman_mid_apply)
            helper.start()
            res = session.run(duration_seconds=5.0)
            helper.join(timeout=3.0)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "deadman_timeout")
            # Only the single in-flight write before deadman should have been applied
            self.assertEqual(res["applied_count"], 1)
            self.assertEqual(post_restore_writes, [])
            # Verify baseline_restored logged exactly once
            log_events = [
                json.loads(line)
                for line in Path(session.log_path).read_text(encoding="utf-8").splitlines()
            ]
            restored_events = [e for e in log_events if e["event"] == "baseline_restored"]
            self.assertEqual(len(restored_events), 1)
            self.assertEqual(restored_events[0]["trigger"], "deadman_timeout")
            # Baseline governor must be intact
            self.assertEqual(
                (sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor")
                .read_text(encoding="utf-8")
                .strip(),
                "interactive",
            )

    def test_thermal_stepdown_burst_to_balanced_to_recon_and_critical_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            tz0_temp = sys_root / "class/thermal/thermal_zone0/temp"
            os.chmod(tz0_temp, 0o644)
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            # Sequence of tsens deci-degree values per sample (first read is baseline)
            temp_sequence = iter(["450", "750", "820", "830", "790", "840", "850", "910"])
            from deck.lab.power_profile import profiles as profiles_mod

            orig_sample = profiles_mod.sample_telemetry

            def scripted_sample(sys_root: str = "/sys"):
                nxt = next(temp_sequence, "910")
                tz0_temp.write_text(f"{nxt}\n", encoding="utf-8")
                return orig_sample(sys_root=sys_root)

            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=10.0,
                interval_seconds=0.05,
                max_temp_c=80.0,
                critical_temp_c=90.0,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            with mock.patch.object(
                profiles_mod, "sample_telemetry", side_effect=scripted_sample
            ):
                res = session.run(duration_seconds=5.0)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "thermal_ceiling")
            self.assertEqual(res["profile"], "recon_low_heat")
            self.assertEqual(len(res["thermal_stepdowns"]), 2)
            self.assertEqual(res["thermal_stepdowns"][0]["from_profile"], "burst")
            self.assertEqual(res["thermal_stepdowns"][0]["to_profile"], "balanced")
            self.assertEqual(res["thermal_stepdowns"][1]["from_profile"], "balanced")
            self.assertEqual(res["thermal_stepdowns"][1]["to_profile"], "recon_low_heat")

            events = [
                json.loads(line)
                for line in Path(session.log_path).read_text(encoding="utf-8").splitlines()
            ]
            step_events = [e for e in events if e["event"] == "thermal_stepdown"]
            abort_events = [e for e in events if e["event"] == "thermal_abort"]
            restore_events = [e for e in events if e["event"] == "baseline_restored"]
            self.assertEqual(len(step_events), 2)
            self.assertEqual(len(abort_events), 1)
            self.assertEqual(abort_events[0]["reason"], "critical_temp_c_reached")
            self.assertEqual(len(restore_events), 1)
            self.assertEqual(restore_events[0]["trigger"], "thermal_ceiling")
            self.assertEqual(cpu0_gov.read_text(encoding="utf-8").strip(), "interactive")

    def test_thermal_abort_when_max_temp_exceeded_in_recon_low_heat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            tz0_temp = sys_root / "class/thermal/thermal_zone0/temp"
            os.chmod(tz0_temp, 0o644)
            temp_sequence = iter(["450", "820", "830"])
            from deck.lab.power_profile import profiles as profiles_mod

            orig_sample = profiles_mod.sample_telemetry

            def scripted_sample(sys_root: str = "/sys"):
                nxt = next(temp_sequence, "830")
                tz0_temp.write_text(f"{nxt}\n", encoding="utf-8")
                return orig_sample(sys_root=sys_root)

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=10.0,
                interval_seconds=0.05,
                max_temp_c=80.0,
                critical_temp_c=90.0,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "lock"),
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            with mock.patch.object(
                profiles_mod, "sample_telemetry", side_effect=scripted_sample
            ):
                res = session.run(duration_seconds=5.0)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "thermal_ceiling")
            events = [
                json.loads(line)
                for line in Path(session.log_path).read_text(encoding="utf-8").splitlines()
            ]
            abort_events = [e for e in events if e["event"] == "thermal_abort"]
            self.assertEqual(len(abort_events), 1)
            self.assertEqual(
                abort_events[0]["reason"], "max_temp_c_exceeded_in_lowest_profile"
            )
            self.assertEqual(res["restore"]["trigger"], "thermal_ceiling")

    def test_cli_thermal_threshold_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"

            # Invalid threshold: critical_temp_c < max_temp_c -> exit code 2
            bad = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "balanced",
                    "--deadman-seconds",
                    "5",
                    "--max-temp-c",
                    "85",
                    "--critical-temp-c",
                    "80",
                    "--sys-root",
                    str(sys_root),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad.returncode, 2)
            bad_payload = json.loads(bad.stdout)
            self.assertEqual(bad_payload["reason"], "invalid_thermal_thresholds")

            # Valid custom thresholds passed through to session output
            ok = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "balanced",
                    "--deadman-seconds",
                    "5",
                    "--duration-seconds",
                    "0.08",
                    "--interval",
                    "0.05",
                    "--max-temp-c",
                    "75.5",
                    "--critical-temp-c",
                    "88.0",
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
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0)
            ok_payload = json.loads(ok.stdout)
            self.assertEqual(ok_payload["status"], STATUS_OK)
            self.assertEqual(ok_payload["max_temp_c"], 75.5)
            self.assertEqual(ok_payload["critical_temp_c"], 88.0)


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
