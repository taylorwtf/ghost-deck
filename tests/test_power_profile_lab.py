"""Unit and subprocess integration tests for deck/lab/power_profile/."""

from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.power_profile import (
    DEFAULT_BATTERY_GUARD_LOCK_NAME,
    DEFAULT_BATTERY_GUARD_LOCK_PATH,
    DEFAULT_MAX_TEMP_C,
    DEFAULT_OUT_DIR,
    DEFAULT_PROFILES_LOCK_NAME,
    DEFAULT_PROFILES_LOCK_PATH,
    DEFAULT_RESUME_TEMP_C,
    ENV_OPT_IN,
    PACKAGE_DIR,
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
from deck.lab.runtime import (
    ENV_RUNTIME_ROOT,
    STANDBY_LOCK_IO_ERROR_PREFIX,
    LockResult,
    is_lock_held,
)
from deck.lab.power_profile.battery_guard import (
    BatteryGuard,
    evaluate_hysteresis,
    evaluate_hysteresis_decision,
    format_guard_state,
    write_guard_state,
)
from deck.lab.power_profile.gates import (
    evaluate_all_gates,
    evaluate_gate_1,
    evaluate_gate_2,
    evaluate_gate_3,
)
from deck.lab.power_profile.io_utils import (
    SingleInstanceLock,
    check_sysfs_available,
    safe_write_text,
    validate_finite_seconds,
)
from deck.lab.power_profile.probe import (
    probe_power_supplies,
    read_battery_telemetry,
    read_thermal_zones,
    read_usb_telemetry,
    read_zram_stats,
    run_benchmark,
    run_capability_probe,
)
from deck.lab.power_profile.profiles import (
    PowerProfileSession,
    capture_baseline_snapshot,
    load_baseline_snapshot,
    plan_profile_writes,
    restore_saved_baseline,
    restore_snapshot,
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
            self.assertEqual(status["partial_mounts"], [])

            # 4. Partial fallback mount (battery-only bind mount) -> rejected with clear diagnostic
            bat_subpath = f"{pop_sys}/class/power_supply/battery"
            (proc_dir / "mounts").write_text(
                f"proc /proc proc rw,relatime 0 0\n"
                f"sysfs {bat_subpath} sysfs rw,relatime 0 0\n",
                encoding="utf-8",
            )
            partial_status = check_sysfs_available(
                sys_root=str(pop_sys), proc_root=str(proc_dir)
            )
            self.assertFalse(partial_status["available"])
            self.assertFalse(partial_status["proc_mounts_sysfs"])
            self.assertEqual(partial_status["reason"], "sysfs_partial_mount_only")
            self.assertEqual(partial_status["partial_mounts"], [bat_subpath])
            self.assertIn(bat_subpath, partial_status["diagnostic"])

            # 5. Full sysfs entry at exact sys_root -> available=True, reason="ok"
            (proc_dir / "mounts").write_text(
                f"proc /proc proc rw,relatime 0 0\n"
                f"sysfs {pop_sys} sysfs rw,relatime 0 0\n",
                encoding="utf-8",
            )
            full_status = check_sysfs_available(
                sys_root=str(pop_sys), proc_root=str(proc_dir)
            )
            self.assertTrue(full_status["available"])
            self.assertTrue(full_status["proc_mounts_sysfs"])
            self.assertEqual(full_status["reason"], "ok")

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
            self.assertEqual(bat["capacity_pct"], 65)

    def test_read_battery_telemetry_validates_capacity_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cap_file = sys_root / "class" / "power_supply" / "battery" / "capacity"

            for raw_val, expected_pct in [
                ("0", 0),
                ("100", 100),
                ("-1", None),
                ("101", None),
                ("255", None),
                ("nan", None),
                ("", None),
            ]:
                with self.subTest(raw_capacity=raw_val):
                    os.chmod(cap_file, 0o644)
                    cap_file.write_text(f"{raw_val}\n", encoding="utf-8")
                    os.chmod(cap_file, 0o444)
                    bat = read_battery_telemetry(str(sys_root))
                    self.assertEqual(bat["capacity"], raw_val)
                    self.assertEqual(bat["capacity_pct"], expected_pct)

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
            self.assertFalse(os.path.exists(snap_path))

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

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "SIGHUP unavailable on platform")
    def test_sighup_subprocess_restores_governors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            snap_path = Path(tmp) / "snap.json"
            log_path = Path(tmp) / "log.jsonl"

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
                    str(snap_path),
                    "--log-path",
                    str(log_path),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
            )
            try:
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
                self.assertTrue(snap_path.exists())

                proc.send_signal(signal.SIGHUP)
                stdout, _ = proc.communicate(timeout=5.0)
                self.assertEqual(proc.returncode, 0)
                payload = json.loads(stdout)
                self.assertEqual(payload["reason"], "signal_SIGHUP")
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "interactive"
                )
                self.assertEqual(
                    gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
                )
                self.assertFalse(snap_path.exists())
                events = [
                    json.loads(line)
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                restored_events = [
                    e for e in events if e.get("event") == "baseline_restored"
                ]
                self.assertEqual(len(restored_events), 1)
                self.assertEqual(restored_events[0]["trigger"], "signal_SIGHUP")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "SIGHUP unavailable on platform")
    def test_sighup_sig_ign_preserved_for_nohup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            snap_path = Path(tmp) / "snap.json"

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
                    str(snap_path),
                    "--log-path",
                    os.path.join(tmp, "log.jsonl"),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if cpu0_gov.read_text(encoding="utf-8").strip() == "powersave":
                        break
                    time.sleep(0.05)
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "powersave"
                )

                proc.send_signal(signal.SIGHUP)
                time.sleep(0.25)
                self.assertIsNone(proc.poll())
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "powersave"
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
                self.assertFalse(snap_path.exists())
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

    def test_lock_io_error_raises_oserror_and_returns_standby_write_error(self) -> None:
        bad_lock_path = "/dev/null/cannot_create/test.lock"
        lock = SingleInstanceLock(bad_lock_path)
        with self.assertRaises(NotADirectoryError) as ctx:
            lock.acquire()
        self.assertEqual(ctx.exception.errno, errno.ENOTDIR)
        self.assertEqual(ctx.exception.filename, bad_lock_path)
        self.assertFalse(lock.locked)

        # Edge cases: None or non-integer errno suffixes raise OSError without ValueError,
        # and valid errno preserves specific OSError subclasses (e.g. PermissionError).
        for raw_reason in (
            f"{STANDBY_LOCK_IO_ERROR_PREFIX}None",
            f"{STANDBY_LOCK_IO_ERROR_PREFIX}notanint",
        ):
            synthetic_res = LockResult(
                acquired=False,
                status="STANDBY",
                reason=raw_reason,
                lock_path=bad_lock_path,
                owner_pid=None,
            )
            with mock.patch.object(lock, "try_acquire", return_value=synthetic_res):
                with self.assertRaises(OSError) as err_ctx:
                    lock.acquire()
            self.assertIn(raw_reason, str(err_ctx.exception))
            self.assertIn(bad_lock_path, str(err_ctx.exception))

        eacces_res = LockResult(
            acquired=False,
            status="STANDBY",
            reason=f"{STANDBY_LOCK_IO_ERROR_PREFIX}{errno.EACCES}",
            lock_path=bad_lock_path,
            owner_pid=None,
        )
        with mock.patch.object(lock, "try_acquire", return_value=eacces_res):
            with self.assertRaises(PermissionError) as perm_ctx:
                lock.acquire()
        self.assertEqual(perm_ctx.exception.errno, errno.EACCES)
        self.assertEqual(perm_ctx.exception.filename, bad_lock_path)

        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")

            session = PowerProfileSession(
                profile="balanced",
                deadman_seconds=5.0,
                sys_root=str(sys_root),
                lock_path=bad_lock_path,
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_session = session.run(duration_seconds=0.1)
            self.assertEqual(res_session["status"], STATUS_STANDBY)
            self.assertEqual(res_session["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("NotADirectoryError", res_session["error"])

            res_restore = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=bad_lock_path,
                snapshot_path=os.path.join(tmp, "snap.json"),
                log_path=os.path.join(tmp, "log.jsonl"),
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_restore["status"], STATUS_STANDBY)
            self.assertEqual(res_restore["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("NotADirectoryError", res_restore["error"])

            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=bad_lock_path,
                guard_state_path=os.path.join(tmp, "guard.state"),
                log_path=os.path.join(tmp, "guard.jsonl"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_guard = guard.run(once=True)
            self.assertEqual(res_guard["status"], STATUS_STANDBY)
            self.assertEqual(res_guard["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("NotADirectoryError", res_guard["error"])

    def test_sigkill_preserves_baseline_snapshot_across_subsequent_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            cpu0_max = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_max_freq"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            lock_path = os.path.join(tmp, "profiles.lock")
            log_path = os.path.join(tmp, "profile_session.jsonl")

            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "burst",
                    "--deadman-seconds",
                    "30",
                    "--interval",
                    "0.1",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    lock_path,
                    "--snapshot-path",
                    snap_path,
                    "--log-path",
                    log_path,
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if (
                        cpu0_gov.read_text(encoding="utf-8").strip() == "performance"
                        and os.path.isfile(snap_path)
                    ):
                        break
                    time.sleep(0.05)
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "performance"
                )
                self.assertTrue(os.path.isfile(snap_path))
                proc.kill()
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            # After SIGKILL, governors are still mutated and snapshot still holds original baseline
            self.assertEqual(
                cpu0_gov.read_text(encoding="utf-8").strip(), "performance"
            )
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "performance"
            )
            saved = json.loads(Path(snap_path).read_text(encoding="utf-8"))
            self.assertEqual(
                saved["cpufreq"]["cpu0"]["scaling_governor"]["value"], "interactive"
            )

            # Starting a new session must preserve the on-disk snapshot rather than clobbering it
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
            res = session.run(duration_seconds=0.1)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(
                cpu0_gov.read_text(encoding="utf-8").strip(), "interactive"
            )
            self.assertEqual(cpu0_max.read_text(encoding="utf-8").strip(), "2016000")
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )
            self.assertFalse(os.path.exists(snap_path))

    def test_cli_restore_after_sigkill_and_stale_reboot_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            lock_path = os.path.join(tmp, "profiles.lock")
            log_path = os.path.join(tmp, "profile_session.jsonl")

            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "burst",
                    "--deadman-seconds",
                    "30",
                    "--interval",
                    "0.1",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    lock_path,
                    "--snapshot-path",
                    snap_path,
                    "--log-path",
                    log_path,
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if (
                        cpu0_gov.read_text(encoding="utf-8").strip() == "performance"
                        and os.path.isfile(snap_path)
                    ):
                        break
                    time.sleep(0.05)
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "performance"
                )
                proc.kill()
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            saved_snapshot_copy = Path(snap_path).read_text(encoding="utf-8")

            # CLI --restore replays baseline, logs baseline_restored, and unlinks snapshot
            restore_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--restore",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    lock_path,
                    "--snapshot-path",
                    snap_path,
                    "--log-path",
                    log_path,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(restore_proc.returncode, 0)
            payload = json.loads(restore_proc.stdout)
            self.assertEqual(payload["status"], STATUS_OK)
            self.assertEqual(payload["mode"], "restore")
            self.assertTrue(payload["snapshot_removed"])
            self.assertEqual(payload["restore"]["error_count"], 0)
            self.assertGreater(payload["restore"]["restored_count"], 0)
            self.assertFalse(os.path.exists(snap_path))
            self.assertEqual(
                cpu0_gov.read_text(encoding="utf-8").strip(), "interactive"
            )
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )

            events = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
            ]
            restore_events = [
                e
                for e in events
                if e.get("event") == "baseline_restored"
                and e.get("trigger") == "cli_restore"
            ]
            self.assertEqual(len(restore_events), 1)
            self.assertEqual(restore_events[0]["error_count"], 0)

            # Simulate a stale snapshot left across a reboot (sysfs already at defaults)
            Path(snap_path).write_text(saved_snapshot_copy, encoding="utf-8")
            stale_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--restore",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    lock_path,
                    "--snapshot-path",
                    snap_path,
                    "--log-path",
                    log_path,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(stale_proc.returncode, 0)
            stale_payload = json.loads(stale_proc.stdout)
            self.assertEqual(stale_payload["status"], STATUS_OK)
            self.assertTrue(stale_payload["snapshot_removed"])
            self.assertFalse(os.path.exists(snap_path))

    def test_partial_restore_retains_snapshot_until_clean_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            lock_path = os.path.join(tmp, "profiles.lock")
            log_path = os.path.join(tmp, "profile_session.jsonl")

            def fail_gpu_restore(path: str, value: str):
                if path == str(gpu_gov) and value == "msm-adreno-tz":
                    return False, "OSError: simulated partial restore failure"
                return safe_write_text(path, value)

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_gpu_restore,
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertGreater(res["restore"]["error_count"], 0)
            # Snapshot must be retained when error_count > 0
            self.assertTrue(os.path.isfile(snap_path))
            self.assertEqual(
                cpu0_gov.read_text(encoding="utf-8").strip(), "interactive"
            )
            self.assertEqual(gpu_gov.read_text(encoding="utf-8").strip(), "powersave")

            # A failed --restore retry still keeps the snapshot on disk
            retry_fail = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_gpu_restore,
            )
            self.assertEqual(retry_fail["status"], STATUS_STANDBY)
            self.assertEqual(retry_fail["reason"], STANDBY_WRITE_ERROR)
            self.assertFalse(retry_fail["snapshot_removed"])
            self.assertTrue(os.path.isfile(snap_path))

            # Once writes succeed, --restore finishes recovery and unlinks snapshot
            retry_ok = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(retry_ok["status"], STATUS_OK)
            self.assertTrue(retry_ok["snapshot_removed"])
            self.assertEqual(retry_ok["restore"]["error_count"], 0)
            self.assertFalse(os.path.exists(snap_path))
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )

    def test_corrupt_snapshot_and_cli_restore_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            lock_path = os.path.join(tmp, "profiles.lock")
            log_path = os.path.join(tmp, "profile_session.jsonl")

            # 1. Corrupt JSON on startup degrades PowerProfileSession to STANDBY_WRITE_ERROR
            Path(snap_path).write_text("{not valid json", encoding="utf-8")
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = session.run(duration_seconds=0.05)
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(
                cpu0_gov.read_text(encoding="utf-8").strip(), "interactive"
            )
            self.assertEqual(
                Path(snap_path).read_text(encoding="utf-8"), "{not valid json"
            )

            # 2. Schema-invalid JSON also degrades to STANDBY_WRITE_ERROR
            Path(snap_path).write_text(
                json.dumps({"cpufreq": "invalid", "devfreq": {}}), encoding="utf-8"
            )
            res_schema = session.run(duration_seconds=0.05)
            self.assertEqual(res_schema["status"], STATUS_STANDBY)
            self.assertEqual(res_schema["reason"], STANDBY_WRITE_ERROR)

            # 3. --restore with corrupt snapshot returns STANDBY_WRITE_ERROR and preserves file
            res_restore_corrupt = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_restore_corrupt["status"], STATUS_STANDBY)
            self.assertEqual(res_restore_corrupt["reason"], STANDBY_WRITE_ERROR)
            self.assertTrue(os.path.isfile(snap_path))

            # 4. --restore with no snapshot file returns clean STATUS_STANDBY
            os.unlink(snap_path)
            res_missing = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_missing["status"], STATUS_STANDBY)
            self.assertEqual(res_missing["reason"], "no_baseline_snapshot")

            # 5. --restore enforces opt-in, sysfs, and SingleInstanceLock guardrails
            res_opt = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={},
            )
            self.assertEqual(res_opt["status"], STATUS_STANDBY)
            self.assertEqual(res_opt["reason"], STANDBY_OPT_IN_DISABLED)

            res_sys = restore_saved_baseline(
                sys_root=os.path.join(tmp, "missing_sys"),
                lock_path=lock_path,
                snapshot_path=snap_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_sys["status"], STATUS_STANDBY)
            self.assertEqual(res_sys["reason"], STANDBY_SYSFS_UNAVAILABLE)

            with SingleInstanceLock(lock_path):
                res_lock = restore_saved_baseline(
                    sys_root=str(sys_root),
                    lock_path=lock_path,
                    snapshot_path=snap_path,
                    log_path=log_path,
                    env={ENV_OPT_IN: "1"},
                )
                self.assertEqual(res_lock["status"], STATUS_STANDBY)
                self.assertEqual(res_lock["reason"], STANDBY_LOCK_CONTENTION)

            # 6. CLI enforces mutually exclusive required --profile / --restore group
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            both_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "balanced",
                    "--restore",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(both_proc.returncode, 2)

            neither_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(neither_proc.returncode, 2)

    def test_safe_write_text_rejects_missing_symlink_and_non_regular_targets(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1. Missing target must fail and must NOT create the file
            missing = base / "missing_sysfs_node"
            ok, err = safe_write_text(str(missing), "powersave")
            self.assertFalse(ok)
            self.assertIsNotNone(err)
            self.assertFalse(missing.exists())

            # 2. Leaf symlink target must fail without modifying target file
            real_target = base / "real_target.txt"
            real_target.write_text("original-value\n", encoding="utf-8")
            link_target = base / "leaf_symlink"
            os.symlink(real_target, link_target)
            ok_link, err_link = safe_write_text(str(link_target), "overwritten")
            self.assertFalse(ok_link)
            self.assertIsNotNone(err_link)
            self.assertEqual(
                real_target.read_text(encoding="utf-8"), "original-value\n"
            )

            # 3. Non-regular file (directory) must fail
            subdir = base / "not_a_regular_file"
            subdir.mkdir()
            ok_dir, err_dir = safe_write_text(str(subdir), "1")
            self.assertFalse(ok_dir)
            self.assertIsNotNone(err_dir)

            # 4. Non-regular FIFO targets must fail fast without hanging or writing
            if hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"):
                fifo_path = base / "target.fifo"
                os.mkfifo(fifo_path)

                # 4a. Readerless FIFO fails immediately inside os.open (ENXIO)
                start = time.monotonic()
                ok_fifo, err_fifo = safe_write_text(str(fifo_path), "1")
                elapsed = time.monotonic() - start
                self.assertFalse(ok_fifo)
                self.assertIsNotNone(err_fifo)
                self.assertLess(elapsed, 1.0)
                self.assertIn(os.strerror(errno.ENXIO), err_fifo or "")

                # 4b. FIFO with an open reader is rejected by stat.S_ISREG without writing
                reader_fd = os.open(str(fifo_path), os.O_RDONLY | os.O_NONBLOCK)
                try:
                    ok_open_fifo, err_open_fifo = safe_write_text(
                        str(fifo_path), "should-not-write"
                    )
                    self.assertFalse(ok_open_fifo)
                    self.assertIsNotNone(err_open_fifo)
                    self.assertIn("non-regular file", err_open_fifo or "")
                    self.assertEqual(os.read(reader_fd, 64), b"")
                finally:
                    os.close(reader_fd)

            # 5. Character device (/dev/null) is rejected by stat.S_ISREG
            if os.path.exists("/dev/null"):
                ok_devnull, err_devnull = safe_write_text("/dev/null", "1")
                self.assertFalse(ok_devnull)
                self.assertIsNotNone(err_devnull)
                self.assertIn("non-regular file", err_devnull or "")

            # 6. Existing regular file succeeds and truncates longer previous value
            reg_file = base / "scaling_governor"
            reg_file.write_text("interactive-long-value\n", encoding="utf-8")
            ok_reg, err_reg = safe_write_text(str(reg_file), "0")
            self.assertTrue(ok_reg)
            self.assertIsNone(err_reg)
            self.assertEqual(reg_file.read_text(encoding="utf-8"), "0")

    def test_snapshot_validation_rejects_unsafe_paths_symlinks_and_empty_snapshots(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sys_root = _build_synthetic_sysfs(base / "sys")
            outside_target = base / "outside_sys_target.txt"
            snap_path = base / "baseline_snapshot.json"
            lock_path = str(base / "profiles.lock")
            log_path = str(base / "profile_session.jsonl")

            # 1. Outside-sys_root path rejected in load_baseline_snapshot, restore_saved_baseline,
            #    PowerProfileSession.run, and direct restore_snapshot(..., sys_root=...)
            outside_payload = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {
                    "cpu0": {
                        "scaling_governor": {
                            "path": str(outside_target),
                            "value": "pwned",
                        }
                    }
                },
                "devfreq": {},
            }
            snap_path.write_text(json.dumps(outside_payload), encoding="utf-8")
            loaded, load_err = load_baseline_snapshot(
                str(snap_path), sys_root=str(sys_root)
            )
            self.assertIsNone(loaded)
            self.assertIsNotNone(load_err)

            res_restore = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=str(snap_path),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_restore["status"], STATUS_STANDBY)
            self.assertEqual(res_restore["reason"], STANDBY_WRITE_ERROR)
            self.assertFalse(outside_target.exists())
            self.assertTrue(snap_path.is_file())

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=str(snap_path),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_run = session.run(duration_seconds=0.05)
            self.assertEqual(res_run["status"], STATUS_STANDBY)
            self.assertEqual(res_run["reason"], STANDBY_WRITE_ERROR)
            self.assertFalse(outside_target.exists())
            self.assertTrue(snap_path.is_file())

            write_calls = []

            def tracking_write(path: str, value: str):
                write_calls.append((path, value))
                return True, None

            direct_res = restore_snapshot(
                outside_payload, write_fn=tracking_write, sys_root=str(sys_root)
            )
            self.assertEqual(direct_res["restored_count"], 0)
            self.assertEqual(direct_res["error_count"], 1)
            self.assertEqual(write_calls, [])

            # 2. Traversal segments ('..') rejected
            traversal_path = os.path.join(
                str(sys_root),
                "devices",
                "system",
                "cpu",
                "cpu0",
                "cpufreq",
                "..",
                "..",
                "..",
                "..",
                "..",
                "outside_sys_target.txt",
            )
            traversal_payload = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {
                    "cpu0": {
                        "scaling_governor": {
                            "path": traversal_path,
                            "value": "interactive",
                        }
                    }
                },
                "devfreq": {},
            }
            snap_path.write_text(json.dumps(traversal_payload), encoding="utf-8")
            loaded_trav, err_trav = load_baseline_snapshot(
                str(snap_path), sys_root=str(sys_root)
            )
            self.assertIsNone(loaded_trav)
            self.assertIn("..", err_trav or "")

            # 3. Disallowed attribute names rejected
            disallowed_payload = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {
                    "cpu0": {
                        "scaling_cur_freq": {
                            "path": str(
                                sys_root
                                / "devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"
                            ),
                            "value": "2016000",
                        }
                    }
                },
                "devfreq": {},
            }
            snap_path.write_text(json.dumps(disallowed_payload), encoding="utf-8")
            loaded_attr, err_attr = load_baseline_snapshot(
                str(snap_path), sys_root=str(sys_root)
            )
            self.assertIsNone(loaded_attr)
            self.assertIn("Disallowed", err_attr or "")

            # 4. Empty snapshots rejected
            for empty_payload in (
                {"utc": "2026-01-01T00:00:00Z", "cpufreq": {}, "devfreq": {}},
                {"utc": "2026-01-01T00:00:00Z", "cpufreq": {"cpu0": {}}, "devfreq": {}},
            ):
                snap_path.write_text(json.dumps(empty_payload), encoding="utf-8")
                loaded_empty, err_empty = load_baseline_snapshot(
                    str(snap_path), sys_root=str(sys_root)
                )
                self.assertIsNone(loaded_empty)
                self.assertIn("no restorable", (err_empty or "").lower())

            # 5. Symlink snapshot file rejected and preserved
            valid_payload = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {
                    "cpu0": {
                        "scaling_governor": {
                            "path": str(
                                sys_root
                                / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
                            ),
                            "value": "interactive",
                        }
                    }
                },
                "devfreq": {},
            }
            real_snap = base / "real_snapshot.json"
            real_snap.write_text(json.dumps(valid_payload), encoding="utf-8")
            symlink_snap = base / "symlink_snapshot.json"
            os.symlink(real_snap, symlink_snap)
            loaded_sym, err_sym = load_baseline_snapshot(
                str(symlink_snap), sys_root=str(sys_root)
            )
            self.assertIsNone(loaded_sym)
            self.assertIn("symlink", (err_sym or "").lower())
            res_sym = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=str(symlink_snap),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res_sym["status"], STATUS_STANDBY)
            self.assertEqual(res_sym["reason"], STANDBY_WRITE_ERROR)
            self.assertTrue(os.path.islink(symlink_snap))

            # 6. Leaf symlink write target inside sys_root rejected
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            os.unlink(cpu0_gov)
            outside_target.write_text("keep-me\n", encoding="utf-8")
            os.symlink(outside_target, cpu0_gov)
            snap_path.write_text(json.dumps(valid_payload), encoding="utf-8")
            loaded_leaf_sym, err_leaf_sym = load_baseline_snapshot(
                str(snap_path), sys_root=str(sys_root)
            )
            self.assertIsNone(loaded_leaf_sym)
            self.assertIn("symlink", (err_leaf_sym or "").lower())
            self.assertEqual(outside_target.read_text(encoding="utf-8"), "keep-me\n")

            # 7. Directory symlink escaping sys_root rejected
            escape_dir = base / "escape_devfreq"
            escape_dir.mkdir()
            escaped_gov = escape_dir / "governor"
            escaped_gov.write_text("untouched\n", encoding="utf-8")
            bad_dev_link = sys_root / "class/devfreq/evil_dev"
            os.symlink(escape_dir, bad_dev_link)
            escape_payload = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {},
                "devfreq": {
                    "evil_dev": {
                        "governor": {
                            "path": str(bad_dev_link / "governor"),
                            "value": "pwned",
                        }
                    }
                },
            }
            snap_path.write_text(json.dumps(escape_payload), encoding="utf-8")
            loaded_esc, err_esc = load_baseline_snapshot(
                str(snap_path), sys_root=str(sys_root)
            )
            self.assertIsNone(loaded_esc)
            self.assertIn("outside sys_root", err_esc or "")
            self.assertEqual(escaped_gov.read_text(encoding="utf-8"), "untouched\n")

    def test_valid_sysfs_class_directory_symlinks_allowed_in_snapshot_restore(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sys_root = _build_synthetic_sysfs(base / "sys")

            # Replace /sys/class/devfreq/<gpu> with a Linux-style kernel symlink into /sys/devices/...
            gpu_name = "1c00000.qcom,kgsl-3d0"
            real_gpu_dir = (
                sys_root / "devices" / "platform" / gpu_name / "devfreq" / gpu_name
            )
            _write_node(real_gpu_dir / "governor", "powersave\n", 0o644)
            _write_node(real_gpu_dir / "min_freq", "133330000\n", 0o644)
            _write_node(real_gpu_dir / "max_freq", "400000000\n", 0o644)

            class_gpu_dir = sys_root / "class" / "devfreq" / gpu_name
            for child in list(class_gpu_dir.iterdir()):
                child.unlink()
            class_gpu_dir.rmdir()
            os.symlink(
                os.path.join("..", "..", "devices", "platform", gpu_name, "devfreq", gpu_name),
                class_gpu_dir,
            )

            # Replace /sys/devices/system/cpu/cpu0/cpufreq with a kernel symlink to ../cpufreq/policy0
            policy0_dir = sys_root / "devices" / "system" / "cpu" / "cpufreq" / "policy0"
            _write_node(policy0_dir / "scaling_governor", "powersave\n", 0o644)
            _write_node(policy0_dir / "scaling_max_freq", "1401600\n", 0o644)
            cpu0_cpufreq = sys_root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
            for child in list(cpu0_cpufreq.iterdir()):
                child.unlink()
            cpu0_cpufreq.rmdir()
            os.symlink(
                os.path.join("..", "cpufreq", "policy0"),
                cpu0_cpufreq,
            )

            snap_path = base / "baseline_snapshot.json"
            payload = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {
                    "cpu0": {
                        "scaling_governor": {
                            "path": str(cpu0_cpufreq / "scaling_governor"),
                            "value": "interactive",
                        },
                        "scaling_max_freq": {
                            "path": str(cpu0_cpufreq / "scaling_max_freq"),
                            "value": "2016000",
                        },
                    }
                },
                "devfreq": {
                    gpu_name: {
                        "governor": {
                            "path": str(class_gpu_dir / "governor"),
                            "value": "msm-adreno-tz",
                        },
                        "max_freq": {
                            "path": str(class_gpu_dir / "max_freq"),
                            "value": "650000000",
                        },
                    }
                },
            }
            snap_path.write_text(json.dumps(payload), encoding="utf-8")

            loaded, load_err = load_baseline_snapshot(
                str(snap_path), sys_root=str(sys_root)
            )
            self.assertIsNotNone(loaded)
            self.assertIsNone(load_err)

            res = restore_saved_baseline(
                sys_root=str(sys_root),
                lock_path=str(base / "profiles.lock"),
                snapshot_path=str(snap_path),
                log_path=str(base / "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertEqual(res["restore"]["restored_count"], 4)
            self.assertTrue(res["snapshot_removed"])
            self.assertFalse(snap_path.exists())
            self.assertEqual(
                (policy0_dir / "scaling_governor").read_text(encoding="utf-8").strip(),
                "interactive",
            )
            self.assertEqual(
                (policy0_dir / "scaling_max_freq").read_text(encoding="utf-8").strip(),
                "2016000",
            )
            self.assertEqual(
                (real_gpu_dir / "governor").read_text(encoding="utf-8").strip(),
                "msm-adreno-tz",
            )
            self.assertEqual(
                (real_gpu_dir / "max_freq").read_text(encoding="utf-8").strip(),
                "650000000",
            )

    def test_mixed_write_only_0o200_and_readable_0o644_nodes_only_mutate_snapshotted_controls(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            cpu0_max = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_max_freq"
            cpu4_gov = sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_governor"
            cpu4_max = sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_max_freq"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            gpu_max = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/max_freq"

            # Make cpu0 governor/max_freq and GPU max_freq write-only (0o200)
            unreadable_paths = {str(cpu0_gov), str(cpu0_max), str(gpu_max)}
            for p in (cpu0_gov, cpu0_max, gpu_max):
                os.chmod(p, 0o200)

            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            self.assertEqual(manifest["status"], STATUS_OK)
            # Stage 1 probe continues reporting write_eligible=True, value=None for 0o200
            cpu0_gov_node = manifest["cpufreq"]["cpus"]["cpu0"]["attributes"][
                "scaling_governor"
            ]
            self.assertTrue(cpu0_gov_node["write_eligible"])
            self.assertIsNone(cpu0_gov_node["value"])

            snapshot = capture_baseline_snapshot(manifest)
            self.assertNotIn("scaling_governor", snapshot["cpufreq"].get("cpu0", {}))
            self.assertNotIn("scaling_max_freq", snapshot["cpufreq"].get("cpu0", {}))
            self.assertNotIn(
                "max_freq",
                snapshot["devfreq"].get("1c00000.qcom,kgsl-3d0", {}),
            )
            self.assertIn("scaling_governor", snapshot["cpufreq"]["cpu4"])
            self.assertIn("governor", snapshot["devfreq"]["1c00000.qcom,kgsl-3d0"])

            planned = plan_profile_writes("recon_low_heat", manifest)
            planned_paths = {item["path"] for item in planned}
            self.assertTrue(planned_paths.isdisjoint(unreadable_paths))
            self.assertEqual(
                planned_paths, {str(cpu4_gov), str(cpu4_max), str(gpu_gov)}
            )

            write_calls = []

            def spy_write(path: str, value: str):
                write_calls.append((path, value))
                return safe_write_text(path, value)

            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "profiles.lock"),
                snapshot_path=snap_path,
                log_path=os.path.join(tmp, "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=spy_write,
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertFalse(os.path.exists(snap_path))

            written_paths = {p for p, _ in write_calls}
            self.assertTrue(written_paths.isdisjoint(unreadable_paths))
            self.assertEqual(
                {item["path"] for item in res["applied"]},
                {str(cpu4_gov), str(cpu4_max), str(gpu_gov)},
            )

            # Readable controls were cleanly restored
            self.assertEqual(cpu4_gov.read_text(encoding="utf-8").strip(), "interactive")
            self.assertEqual(cpu4_max.read_text(encoding="utf-8").strip(), "2016000")
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )

            # Unreadable 0o200 controls remained completely untouched
            for p, expected in (
                (cpu0_gov, "interactive"),
                (cpu0_max, "2016000"),
                (gpu_max, "650000000"),
            ):
                os.chmod(p, 0o644)
                self.assertEqual(p.read_text(encoding="utf-8").strip(), expected)

    def test_all_write_only_0o200_controls_enter_standby_without_writes_or_snapshot(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys", cpu_mode=0o200, devfreq_mode=0o200
            )
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"

            manifest = run_capability_probe(
                sys_root=str(sys_root), env={ENV_OPT_IN: "1"}
            )
            self.assertEqual(manifest["status"], STATUS_OK)
            self.assertEqual(plan_profile_writes("recon_low_heat", manifest), [])
            snapshot = capture_baseline_snapshot(manifest)
            self.assertEqual(snapshot["cpufreq"], {})
            self.assertEqual(snapshot["devfreq"], {})

            write_calls = []

            def spy_write(path: str, value: str):
                write_calls.append((path, value))
                return safe_write_text(path, value)

            snap_path = os.path.join(tmp, "baseline_snapshot.json")
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "profiles.lock"),
                snapshot_path=snap_path,
                log_path=os.path.join(tmp, "profile_session.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=spy_write,
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_NO_WRITABLE_CONTROLS)
            self.assertEqual(write_calls, [])
            self.assertFalse(os.path.exists(snap_path))

            os.chmod(cpu0_gov, 0o644)
            os.chmod(gpu_gov, 0o644)
            self.assertEqual(cpu0_gov.read_text(encoding="utf-8").strip(), "interactive")
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )

    def test_preexisting_partial_snapshot_filters_uncovered_writes_and_preserves_on_zero_overlap(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            cpu0_max = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_max_freq"
            cpu4_gov = sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_governor"
            cpu4_max = sys_root / "devices/system/cpu/cpu4/cpufreq/scaling_max_freq"
            gpu_gov = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/governor"
            gpu_max = sys_root / "class/devfreq/1c00000.qcom,kgsl-3d0/max_freq"
            snap_path = Path(tmp) / "baseline_snapshot.json"
            lock_path = os.path.join(tmp, "profiles.lock")
            log_path = os.path.join(tmp, "profile_session.jsonl")

            # Part 1: Partial snapshot covers only cpu0 while cpu4 and GPU are also 0o644
            partial_snapshot = {
                "utc": "2026-01-01T00:00:00Z",
                "cpufreq": {
                    "cpu0": {
                        "scaling_governor": {
                            "path": str(cpu0_gov),
                            "value": "interactive",
                        },
                        "scaling_max_freq": {
                            "path": str(cpu0_max),
                            "value": "2016000",
                        },
                    }
                },
                "devfreq": {},
            }
            snap_path.write_text(json.dumps(partial_snapshot), encoding="utf-8")
            # Simulate cpu0 left mutated after a prior SIGKILL
            cpu0_gov.write_text("performance\n", encoding="utf-8")

            write_calls = []

            def spy_write(path: str, value: str):
                write_calls.append((path, value))
                return safe_write_text(path, value)

            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=str(snap_path),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=spy_write,
                install_signals=False,
            )
            res = session.run(duration_seconds=0.08)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["restore"]["error_count"], 0)
            self.assertFalse(snap_path.exists())

            # Only cpu0 controls covered by the snapshot were mutated/restored
            self.assertEqual(
                {item["path"] for item in res["applied"]},
                {str(cpu0_gov), str(cpu0_max)},
            )
            self.assertEqual(
                {p for p, _ in write_calls},
                {str(cpu0_gov), str(cpu0_max)},
            )
            self.assertEqual(cpu0_gov.read_text(encoding="utf-8").strip(), "interactive")
            self.assertEqual(cpu0_max.read_text(encoding="utf-8").strip(), "2016000")
            self.assertEqual(cpu4_gov.read_text(encoding="utf-8").strip(), "interactive")
            self.assertEqual(cpu4_max.read_text(encoding="utf-8").strip(), "2016000")
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )
            self.assertEqual(gpu_max.read_text(encoding="utf-8").strip(), "650000000")

            # Part 2: Pre-existing snapshot has zero overlap with currently writable controls
            raw_snapshot_text = json.dumps(partial_snapshot)
            snap_path.write_text(raw_snapshot_text, encoding="utf-8")
            os.chmod(cpu0_gov, 0o444)
            os.chmod(cpu0_max, 0o444)
            write_calls.clear()

            session_zero = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                snapshot_path=str(snap_path),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=spy_write,
                install_signals=False,
            )
            res_zero = session_zero.run(duration_seconds=0.08)
            self.assertEqual(res_zero["status"], STATUS_STANDBY)
            self.assertEqual(res_zero["reason"], STANDBY_NO_WRITABLE_CONTROLS)
            self.assertEqual(write_calls, [])
            # Existing snapshot file must be preserved untouched on standby exit
            self.assertTrue(snap_path.is_file())
            self.assertEqual(snap_path.read_text(encoding="utf-8"), raw_snapshot_text)
            self.assertEqual(cpu4_gov.read_text(encoding="utf-8").strip(), "interactive")
            self.assertEqual(
                gpu_gov.read_text(encoding="utf-8").strip(), "msm-adreno-tz"
            )


class TestBatteryGuard(unittest.TestCase):
    def test_hysteresis_state_machine(self) -> None:
        self.assertEqual(evaluate_hysteresis(0, "paused"), "charging")
        self.assertEqual(evaluate_hysteresis(100, "charging"), "paused")
        self.assertEqual(evaluate_hysteresis(80, "charging"), "paused")
        self.assertEqual(evaluate_hysteresis(85, "charging"), "paused")
        self.assertEqual(evaluate_hysteresis(79, "paused"), "paused")
        self.assertEqual(evaluate_hysteresis(41, "paused"), "paused")
        self.assertEqual(evaluate_hysteresis(40, "paused"), "charging")
        self.assertEqual(evaluate_hysteresis(35, "paused"), "charging")
        self.assertEqual(evaluate_hysteresis(55, "charging"), "charging")

    def test_evaluate_hysteresis_rejects_out_of_range_and_invalid_types(self) -> None:
        for invalid in (-1, 101, 255, True, False, None, "50", 50.5):
            with self.subTest(capacity_pct=invalid):
                with self.assertRaises(ValueError):
                    evaluate_hysteresis(invalid, "charging")  # type: ignore[arg-type]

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
                    if (
                        ctrl_file.read_text(encoding="utf-8").strip() == "0"
                        and os.path.exists(state_path)
                    ):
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

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "SIGHUP unavailable on platform")
    def test_continuous_guard_restores_pmic_on_sighup(self) -> None:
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
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if (
                        ctrl_file.read_text(encoding="utf-8").strip() == "0"
                        and os.path.exists(state_path)
                    ):
                        break
                    time.sleep(0.05)
                self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
                self.assertEqual(
                    Path(state_path).read_text(encoding="utf-8").split()[0], "paused"
                )

                proc.send_signal(signal.SIGHUP)
                stdout, _ = proc.communicate(timeout=5.0)
                self.assertEqual(proc.returncode, 0)
                payload = json.loads(stdout)
                self.assertEqual(payload["reason"], "signal_SIGHUP")
                self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
                self.assertEqual(
                    Path(state_path).read_text(encoding="utf-8").split()[0], "off"
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "SIGHUP unavailable on platform")
    def test_continuous_guard_preserves_sighup_sig_ign_for_nohup(self) -> None:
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
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if (
                        ctrl_file.read_text(encoding="utf-8").strip() == "0"
                        and os.path.exists(state_path)
                    ):
                        break
                    time.sleep(0.05)
                self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")

                proc.send_signal(signal.SIGHUP)
                time.sleep(0.25)
                self.assertIsNone(proc.poll())
                self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")

                proc.send_signal(signal.SIGTERM)
                stdout, _ = proc.communicate(timeout=5.0)
                self.assertEqual(proc.returncode, 0)
                payload = json.loads(stdout)
                self.assertEqual(payload["reason"], "signal_SIGTERM")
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

    def test_out_of_range_initial_capacity_enters_standby_without_pmic_write(self) -> None:
        for raw_cap in ("255", "-1", "101", "invalid"):
            with self.subTest(raw_capacity=raw_cap):
                with tempfile.TemporaryDirectory() as tmp:
                    sys_root = _build_synthetic_sysfs(
                        Path(tmp) / "sys",
                        pmic_attr="charging_enabled",
                        pmic_value="1",
                        pmic_mode=0o644,
                        capacity=raw_cap,
                    )
                    ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
                    state_path = os.path.join(tmp, "guard.state")
                    log_path = os.path.join(tmp, "guard.jsonl")
                    writes = []

                    def recording_write(path: str, value: str):
                        writes.append((path, value))
                        return safe_write_text(path, value)

                    guard = BatteryGuard(
                        sys_root=str(sys_root),
                        lock_path=os.path.join(tmp, "guard.lock"),
                        guard_state_path=state_path,
                        log_path=log_path,
                        env={ENV_OPT_IN: "1"},
                        write_fn=recording_write,
                        install_signals=False,
                    )
                    res = guard.run(once=True)
                    self.assertEqual(res["status"], STATUS_STANDBY)
                    self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)
                    self.assertEqual(res["raw_capacity"], raw_cap)
                    self.assertIn(raw_cap, res["message"])
                    self.assertEqual(writes, [])
                    self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
                    state_tokens = Path(state_path).read_text(encoding="utf-8").split()
                    self.assertEqual(state_tokens[:2], ["standby", "0"])
                    self.assertFalse(os.path.exists(log_path))

    def test_mid_run_out_of_range_capacity_restores_pmic_and_enters_standby(self) -> None:
        for glitch_cap in ("255", "-1"):
            with self.subTest(glitch_capacity=glitch_cap):
                with tempfile.TemporaryDirectory() as tmp:
                    sys_root = _build_synthetic_sysfs(
                        Path(tmp) / "sys",
                        pmic_attr="charging_enabled",
                        pmic_value="1",
                        pmic_mode=0o644,
                        capacity="85",
                    )
                    ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
                    cap_file = sys_root / "class/power_supply/battery/capacity"
                    state_path = os.path.join(tmp, "guard.state")
                    log_path = os.path.join(tmp, "guard.jsonl")
                    writes = []

                    def recording_write(path: str, value: str):
                        writes.append((path, value))
                        res = safe_write_text(path, value)
                        if len(writes) == 1:
                            # After cycle 0 pauses charging at 85%, inject sentinel glitch
                            os.chmod(cap_file, 0o644)
                            cap_file.write_text(f"{glitch_cap}\n", encoding="utf-8")
                            os.chmod(cap_file, 0o444)
                        return res

                    guard = BatteryGuard(
                        interval_seconds=0.05,
                        sys_root=str(sys_root),
                        lock_path=os.path.join(tmp, "guard.lock"),
                        guard_state_path=state_path,
                        log_path=log_path,
                        env={ENV_OPT_IN: "1"},
                        write_fn=recording_write,
                        install_signals=False,
                    )
                    res = guard.run(max_cycles=3)
                    self.assertEqual(res["status"], STATUS_STANDBY)
                    self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)
                    self.assertEqual(res["cycles"], 1)
                    self.assertEqual(res["raw_capacity"], glitch_cap)
                    self.assertIn(glitch_cap, res["message"])
                    self.assertEqual(
                        writes,
                        [(str(ctrl_file), "0"), (str(ctrl_file), "1")],
                    )
                    self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
                    self.assertEqual(
                        res["restored_pmic"],
                        {
                            "ok": True,
                            "error": None,
                            "path": str(ctrl_file),
                            "value": "1",
                        },
                    )
                    state_tokens = Path(state_path).read_text(encoding="utf-8").split()
                    self.assertEqual(state_tokens[:2], ["standby", "0"])
                    log_lines = [
                        json.loads(line)
                        for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(len(log_lines), 1)
                    self.assertEqual(log_lines[0]["capacity_pct"], 85)

    def test_guard_run_defensively_blocks_bypassed_out_of_range_capacity(self) -> None:
        for invalid_cap in (255, -1, True, False):
            with self.subTest(capacity_pct=invalid_cap):
                with tempfile.TemporaryDirectory() as tmp:
                    sys_root = _build_synthetic_sysfs(
                        Path(tmp) / "sys",
                        pmic_attr="charging_enabled",
                        pmic_value="1",
                        pmic_mode=0o644,
                        capacity="50",
                    )
                    ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
                    state_path = os.path.join(tmp, "guard.state")
                    log_path = os.path.join(tmp, "guard.jsonl")
                    writes = []

                    def recording_write(path: str, value: str):
                        writes.append((path, value))
                        return safe_write_text(path, value)

                    guard = BatteryGuard(
                        sys_root=str(sys_root),
                        lock_path=os.path.join(tmp, "guard.lock"),
                        guard_state_path=state_path,
                        log_path=log_path,
                        env={ENV_OPT_IN: "1"},
                        write_fn=recording_write,
                        install_signals=False,
                    )
                    with mock.patch(
                        "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                        return_value={"capacity_pct": invalid_cap, "mW": 1500.0},
                    ):
                        res = guard.run(once=True)

                    self.assertEqual(res["status"], STATUS_STANDBY)
                    self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)
                    self.assertEqual(writes, [])
                    self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
                    state_tokens = Path(state_path).read_text(encoding="utf-8").split()
                    self.assertEqual(state_tokens[:2], ["standby", "0"])
                    self.assertFalse(os.path.exists(log_path))

    def test_sigterm_restores_pmic_exactly_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            lock_path = os.path.join(tmp, "guard.lock")
            writes = []

            guard: BatteryGuard

            def recording_write(path: str, value: str):
                writes.append((path, value))
                res = safe_write_text(path, value)
                if len(writes) == 1:
                    guard._on_signal(signal.SIGTERM, None)
                return res

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            res = guard.run()
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "signal_SIGTERM")
            self.assertEqual(
                res["restored_pmic"],
                {
                    "ok": True,
                    "error": None,
                    "path": str(ctrl_file),
                    "value": "1",
                },
            )
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "off"
            )
            with SingleInstanceLock(lock_path):
                pass

    def test_unreadable_telemetry_restores_pmic_once_and_preserves_standby(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            cap_file = sys_root / "class/power_supply/battery/capacity"
            state_path = os.path.join(tmp, "guard.state")
            lock_path = os.path.join(tmp, "guard.lock")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                res = safe_write_text(path, value)
                if len(writes) == 1 and cap_file.exists():
                    os.unlink(cap_file)
                return res

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            res = guard.run()
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)
            self.assertEqual(res["cycles"], 1)
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )
            with SingleInstanceLock(lock_path):
                pass

    def test_write_error_restores_pmic_only_after_prior_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: cycle 0 mutates PMIC, cycle 1 write fails -> restore once & keep standby
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_after",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            cap_file = sys_root / "class/power_supply/battery/capacity"
            state_path = os.path.join(tmp, "guard_after.state")
            lock_path = os.path.join(tmp, "guard_after.lock")
            writes = []

            def flaky_write(path: str, value: str):
                writes.append((path, value))
                if len(writes) == 1:
                    res = safe_write_text(path, value)
                    os.chmod(cap_file, 0o644)
                    cap_file.write_text("35\n", encoding="utf-8")
                    os.chmod(cap_file, 0o444)
                    return res
                if len(writes) == 2:
                    return False, "OSError: simulated write failure"
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard_after.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=flaky_write,
                install_signals=False,
            )
            res = guard.run()
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(res["cycles"], 1)
            self.assertEqual(
                writes,
                [(str(ctrl_file), "0"), (str(ctrl_file), "1"), (str(ctrl_file), "1")],
            )
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )
            with SingleInstanceLock(lock_path):
                pass

            # Case 2: cycle 0 write fails before any mutation -> skip restoration
            sys_root_before = _build_synthetic_sysfs(
                Path(tmp) / "sys_before",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file_before = (
                sys_root_before / "class/power_supply/battery/charging_enabled"
            )
            state_path_before = os.path.join(tmp, "guard_before.state")
            lock_path_before = os.path.join(tmp, "guard_before.lock")
            writes_before = []

            def failing_write(path: str, value: str):
                writes_before.append((path, value))
                return False, "PermissionError: denied"

            guard_before = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root_before),
                lock_path=lock_path_before,
                guard_state_path=state_path_before,
                log_path=os.path.join(tmp, "guard_before.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=failing_write,
                install_signals=False,
            )
            res_before = guard_before.run()
            self.assertEqual(res_before["status"], STATUS_STANDBY)
            self.assertEqual(res_before["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(res_before["cycles"], 0)
            self.assertEqual(writes_before, [(str(ctrl_file_before), "0")])
            self.assertEqual(
                Path(state_path_before).read_text(encoding="utf-8").split()[0],
                "standby",
            )
            with SingleInstanceLock(lock_path_before):
                pass

    def test_unexpected_exception_restores_pmic_once_and_releases_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: exception after mutation restores PMIC once and releases lock
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_exc",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard_exc.state")
            lock_path = os.path.join(tmp, "guard_exc.lock")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard_exc.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=[
                    {"capacity_pct": 85, "mW": 1500.0},
                    RuntimeError("boom"),
                ],
            ):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    guard.run()

            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[:2],
                ["off", "85"],
            )
            with SingleInstanceLock(lock_path):
                pass

            # Case 2: exception during finally restore still unregisters signals and releases lock
            sys_root2 = _build_synthetic_sysfs(
                Path(tmp) / "sys_exc2",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file2 = sys_root2 / "class/power_supply/battery/charging_enabled"
            state_path2 = os.path.join(tmp, "guard_exc2.state")
            lock_path2 = os.path.join(tmp, "guard_exc2.lock")
            writes2 = []

            def write_raises_on_restore(path: str, value: str):
                writes2.append((path, value))
                if len(writes2) == 2:
                    raise RuntimeError("restore failed")
                return safe_write_text(path, value)

            guard2 = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root2),
                lock_path=lock_path2,
                guard_state_path=state_path2,
                log_path=os.path.join(tmp, "guard_exc2.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=write_raises_on_restore,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=[
                    {"capacity_pct": 85, "mW": 1500.0},
                    RuntimeError("boom"),
                ],
            ):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    guard2.run()

            self.assertEqual(writes2, [(str(ctrl_file2), "0"), (str(ctrl_file2), "1")])
            self.assertEqual(
                Path(state_path2).read_text(encoding="utf-8").split()[:2],
                ["standby", "85"],
            )
            with SingleInstanceLock(lock_path2):
                pass

    def test_pre_paused_pmic_restores_charge_value_on_exit(self) -> None:
        cases = [
            ("charging_enabled", "battery", "0", "0", "1"),
            ("input_suspend", "battery", "1", "1", "0"),
            ("input_suspend", "usb", "1", "1", "0"),
        ]
        for attr, supply, pre_paused_val, expected_pause, expected_charge in cases:
            with self.subTest(pmic=f"{supply}/{attr}"):
                with tempfile.TemporaryDirectory() as tmp:
                    sys_root = _build_synthetic_sysfs(
                        Path(tmp) / "sys",
                        pmic_attr=attr,
                        pmic_supply=supply,
                        pmic_value=pre_paused_val,
                        pmic_mode=0o644,
                        capacity="85",
                    )
                    ctrl_file = sys_root / "class" / "power_supply" / supply / attr
                    state_path = os.path.join(tmp, "guard.state")
                    lock_path = os.path.join(tmp, "guard.lock")
                    log_path = os.path.join(tmp, "guard.jsonl")
                    writes = []

                    def recording_write(path: str, value: str):
                        writes.append((path, value))
                        return safe_write_text(path, value)

                    guard = BatteryGuard(
                        interval_seconds=0.05,
                        sys_root=str(sys_root),
                        lock_path=lock_path,
                        guard_state_path=state_path,
                        log_path=log_path,
                        env={ENV_OPT_IN: "1"},
                        write_fn=recording_write,
                        install_signals=False,
                    )
                    res = guard.run(max_cycles=1)
                    self.assertEqual(res["status"], STATUS_OK)
                    self.assertEqual(
                        res["restored_pmic"],
                        {
                            "ok": True,
                            "error": None,
                            "path": str(ctrl_file),
                            "value": expected_charge,
                        },
                    )
                    self.assertEqual(
                        writes,
                        [
                            (str(ctrl_file), expected_pause),
                            (str(ctrl_file), expected_charge),
                        ],
                    )
                    self.assertEqual(
                        ctrl_file.read_text(encoding="utf-8").strip(), expected_charge
                    )
                    self.assertEqual(
                        Path(state_path).read_text(encoding="utf-8").split()[0], "off"
                    )

    def test_normal_exit_restore_failure_reports_standby_and_logs_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            lock_path = os.path.join(tmp, "guard.lock")
            log_path = os.path.join(tmp, "guard.jsonl")
            writes = []

            guard: BatteryGuard

            def fail_on_restore(path: str, value: str):
                writes.append((path, value))
                if len(writes) == 1:
                    res = safe_write_text(path, value)
                    guard._on_signal(signal.SIGTERM, None)
                    return res
                return False, "OSError: simulated restore write error"

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_on_restore,
                install_signals=False,
            )
            res = guard.run()
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(res["exit_reason"], "signal_SIGTERM")
            self.assertEqual(res["error"], "OSError: simulated restore write error")
            self.assertEqual(
                res["restored_pmic"],
                {
                    "ok": False,
                    "error": "OSError: simulated restore write error",
                    "path": str(ctrl_file),
                    "value": "1",
                },
            )
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )
            log_records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            restore_errors = [
                rec for rec in log_records if rec.get("event") == "pmic_restore_error"
            ]
            self.assertEqual(len(restore_errors), 1)
            self.assertEqual(restore_errors[0]["exit_reason"], "signal_SIGTERM")
            self.assertEqual(
                restore_errors[0]["error"], "OSError: simulated restore write error"
            )
            self.assertEqual(restore_errors[0]["value"], "1")
            with SingleInstanceLock(lock_path):
                pass

    def test_early_standby_restore_failure_surfaces_restored_pmic_and_logs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: STANDBY_UNREADABLE_TELEMETRY with failed exit restore
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_unreadable",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            cap_file = sys_root / "class/power_supply/battery/capacity"
            state_path = os.path.join(tmp, "guard_unreadable.state")
            lock_path = os.path.join(tmp, "guard_unreadable.lock")
            log_path = os.path.join(tmp, "guard_unreadable.jsonl")
            writes = []

            def fail_restore_unreadable(path: str, value: str):
                writes.append((path, value))
                if len(writes) == 1:
                    res = safe_write_text(path, value)
                    os.unlink(cap_file)
                    return res
                return False, "OSError: restore failed after unreadable telemetry"

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_restore_unreadable,
                install_signals=False,
            )
            res = guard.run()
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)
            self.assertEqual(
                res["restored_pmic"],
                {
                    "ok": False,
                    "error": "OSError: restore failed after unreadable telemetry",
                    "path": str(ctrl_file),
                    "value": "1",
                },
            )
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )
            log_records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            restore_errors = [
                rec for rec in log_records if rec.get("event") == "pmic_restore_error"
            ]
            self.assertEqual(len(restore_errors), 1)
            self.assertEqual(
                restore_errors[0]["exit_reason"], STANDBY_UNREADABLE_TELEMETRY
            )

            # Case 2: STANDBY_WRITE_ERROR on cycle 1 with failed exit restore
            sys_root2 = _build_synthetic_sysfs(
                Path(tmp) / "sys_write_err",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file2 = sys_root2 / "class/power_supply/battery/charging_enabled"
            cap_file2 = sys_root2 / "class/power_supply/battery/capacity"
            state_path2 = os.path.join(tmp, "guard_write_err.state")
            lock_path2 = os.path.join(tmp, "guard_write_err.lock")
            log_path2 = os.path.join(tmp, "guard_write_err.jsonl")
            writes2 = []

            def fail_cycle1_and_restore(path: str, value: str):
                writes2.append((path, value))
                if len(writes2) == 1:
                    res = safe_write_text(path, value)
                    os.chmod(cap_file2, 0o644)
                    cap_file2.write_text("35\n", encoding="utf-8")
                    os.chmod(cap_file2, 0o444)
                    return res
                if len(writes2) == 2:
                    return False, "OSError: cycle 1 write failed"
                return False, "OSError: restore write also failed"

            guard2 = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root2),
                lock_path=lock_path2,
                guard_state_path=state_path2,
                log_path=log_path2,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_cycle1_and_restore,
                install_signals=False,
            )
            res2 = guard2.run()
            self.assertEqual(res2["status"], STATUS_STANDBY)
            self.assertEqual(res2["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(res2["error"], "OSError: cycle 1 write failed")
            self.assertEqual(
                res2["restored_pmic"],
                {
                    "ok": False,
                    "error": "OSError: restore write also failed",
                    "path": str(ctrl_file2),
                    "value": "1",
                },
            )
            self.assertEqual(
                writes2,
                [
                    (str(ctrl_file2), "0"),
                    (str(ctrl_file2), "1"),
                    (str(ctrl_file2), "1"),
                ],
            )
            self.assertEqual(
                Path(state_path2).read_text(encoding="utf-8").split()[0], "standby"
            )
            log_records2 = [
                json.loads(line)
                for line in Path(log_path2).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            restore_errors2 = [
                rec for rec in log_records2 if rec.get("event") == "pmic_restore_error"
            ]
            self.assertEqual(len(restore_errors2), 1)
            self.assertEqual(restore_errors2[0]["exit_reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(
                restore_errors2[0]["error"], "OSError: restore write also failed"
            )

    def test_unexpected_exception_logs_restore_failure_best_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_exc_fail",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard_exc_fail.state")
            lock_path = os.path.join(tmp, "guard_exc_fail.lock")
            log_path = os.path.join(tmp, "guard_exc_fail.jsonl")
            writes = []

            def fail_on_restore(path: str, value: str):
                writes.append((path, value))
                if len(writes) == 2:
                    return False, "OSError: fallback restore failed"
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_on_restore,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=[
                    {"capacity_pct": 85, "mW": 1500.0},
                    RuntimeError("boom"),
                ],
            ):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    guard.run()

            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[:2],
                ["standby", "85"],
            )
            log_records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            restore_errors = [
                rec for rec in log_records if rec.get("event") == "pmic_restore_error"
            ]
            self.assertEqual(len(restore_errors), 1)
            self.assertEqual(restore_errors[0]["exit_reason"], "unexpected_exception")
            self.assertEqual(
                restore_errors[0]["error"], "OSError: fallback restore failed"
            )
            with SingleInstanceLock(lock_path):
                pass

    def test_unexpected_exception_state_write_error_does_not_mask_original_or_block_cleanup(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: write_guard_state raises during successful fallback restore
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_state_err_ok",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard_state_err_ok.state")
            lock_path = os.path.join(tmp, "guard_state_err_ok.lock")
            log_path = os.path.join(tmp, "guard_state_err_ok.jsonl")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )

            real_write_guard_state = write_guard_state
            state_calls = []

            def fail_on_fallback_state_write(path, token, cap, ts=None):
                state_calls.append((token, cap))
                if len(state_calls) == 2:
                    raise RuntimeError("state write exploded")
                return real_write_guard_state(path, token, cap, ts=ts)

            with (
                mock.patch(
                    "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                    side_effect=[
                        {"capacity_pct": 85, "mW": 1500.0},
                        RuntimeError("original boom"),
                    ],
                ),
                mock.patch(
                    "deck.lab.power_profile.battery_guard.write_guard_state",
                    side_effect=fail_on_fallback_state_write,
                ),
                mock.patch.object(
                    guard, "_unregister_signals", wraps=guard._unregister_signals
                ) as mock_unregister,
            ):
                with self.assertRaisesRegex(RuntimeError, "original boom"):
                    guard.run()

            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(state_calls, [("paused", 85), ("off", 85)])
            mock_unregister.assert_called_once()
            log_records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(
                [rec for rec in log_records if rec.get("event") == "pmic_restore_error"],
                [],
            )
            with SingleInstanceLock(lock_path):
                pass

            # Case 2: write_guard_state raises during failed fallback restore;
            # restore error is still logged, signals unregistered, lock released.
            sys_root2 = _build_synthetic_sysfs(
                Path(tmp) / "sys_state_err_fail",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file2 = sys_root2 / "class/power_supply/battery/charging_enabled"
            state_path2 = os.path.join(tmp, "guard_state_err_fail.state")
            lock_path2 = os.path.join(tmp, "guard_state_err_fail.lock")
            log_path2 = os.path.join(tmp, "guard_state_err_fail.jsonl")
            writes2 = []

            def fail_on_restore(path: str, value: str):
                writes2.append((path, value))
                if len(writes2) == 2:
                    return False, "OSError: fallback restore failed"
                return safe_write_text(path, value)

            guard2 = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root2),
                lock_path=lock_path2,
                guard_state_path=state_path2,
                log_path=log_path2,
                env={ENV_OPT_IN: "1"},
                write_fn=fail_on_restore,
                install_signals=False,
            )
            state_calls2 = []

            def fail_on_fallback_state_write2(path, token, cap, ts=None):
                state_calls2.append((token, cap))
                if len(state_calls2) == 2:
                    raise RuntimeError("state write exploded")
                return real_write_guard_state(path, token, cap, ts=ts)

            with (
                mock.patch(
                    "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                    side_effect=[
                        {"capacity_pct": 85, "mW": 1500.0},
                        RuntimeError("original boom 2"),
                    ],
                ),
                mock.patch(
                    "deck.lab.power_profile.battery_guard.write_guard_state",
                    side_effect=fail_on_fallback_state_write2,
                ),
                mock.patch.object(
                    guard2, "_unregister_signals", wraps=guard2._unregister_signals
                ) as mock_unregister2,
            ):
                with self.assertRaisesRegex(RuntimeError, "original boom 2"):
                    guard2.run()

            self.assertEqual(writes2, [(str(ctrl_file2), "0"), (str(ctrl_file2), "1")])
            self.assertEqual(state_calls2, [("paused", 85), ("standby", 85)])
            mock_unregister2.assert_called_once()
            log_records2 = [
                json.loads(line)
                for line in Path(log_path2).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            restore_errors2 = [
                rec for rec in log_records2 if rec.get("event") == "pmic_restore_error"
            ]
            self.assertEqual(len(restore_errors2), 1)
            self.assertEqual(
                restore_errors2[0]["error"], "OSError: fallback restore failed"
            )
            with SingleInstanceLock(lock_path2):
                pass

            # Case 3: write_guard_state raises when fallback restore itself raises;
            # restore error is still logged, signals unregistered, lock released.
            sys_root3 = _build_synthetic_sysfs(
                Path(tmp) / "sys_state_err_raise",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file3 = sys_root3 / "class/power_supply/battery/charging_enabled"
            state_path3 = os.path.join(tmp, "guard_state_err_raise.state")
            lock_path3 = os.path.join(tmp, "guard_state_err_raise.lock")
            log_path3 = os.path.join(tmp, "guard_state_err_raise.jsonl")
            writes3 = []

            def raise_on_restore(path: str, value: str):
                writes3.append((path, value))
                if len(writes3) == 2:
                    raise RuntimeError("restore exploded")
                return safe_write_text(path, value)

            guard3 = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root3),
                lock_path=lock_path3,
                guard_state_path=state_path3,
                log_path=log_path3,
                env={ENV_OPT_IN: "1"},
                write_fn=raise_on_restore,
                install_signals=False,
            )
            state_calls3 = []

            def fail_on_fallback_state_write3(path, token, cap, ts=None):
                state_calls3.append((token, cap))
                if len(state_calls3) == 2:
                    raise RuntimeError("state write exploded")
                return real_write_guard_state(path, token, cap, ts=ts)

            with (
                mock.patch(
                    "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                    side_effect=[
                        {"capacity_pct": 85, "mW": 1500.0},
                        RuntimeError("original boom 3"),
                    ],
                ),
                mock.patch(
                    "deck.lab.power_profile.battery_guard.write_guard_state",
                    side_effect=fail_on_fallback_state_write3,
                ),
                mock.patch.object(
                    guard3, "_unregister_signals", wraps=guard3._unregister_signals
                ) as mock_unregister3,
            ):
                with self.assertRaisesRegex(RuntimeError, "original boom 3"):
                    guard3.run()

            self.assertEqual(writes3, [(str(ctrl_file3), "0"), (str(ctrl_file3), "1")])
            self.assertEqual(state_calls3, [("paused", 85), ("standby", 85)])
            mock_unregister3.assert_called_once()
            log_records3 = [
                json.loads(line)
                for line in Path(log_path3).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            restore_errors3 = [
                rec for rec in log_records3 if rec.get("event") == "pmic_restore_error"
            ]
            self.assertEqual(len(restore_errors3), 1)
            self.assertEqual(
                restore_errors3[0]["error"], "RuntimeError: restore exploded"
            )
            with SingleInstanceLock(lock_path3):
                pass

    def test_once_mode_unexpected_exception_preserves_guard_state_and_skips_restore(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_once_exc",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard_once_exc.state")
            lock_path = os.path.join(tmp, "guard_once_exc.lock")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard_once_exc.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.append_jsonl",
                side_effect=RuntimeError("log boom"),
            ):
                with self.assertRaisesRegex(RuntimeError, "log boom"):
                    guard.run(once=True)

            self.assertEqual(writes, [(str(ctrl_file), "0")])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[:2],
                ["paused", "85"],
            )
            with SingleInstanceLock(lock_path):
                pass

    def test_early_sigterm_during_probe_before_pmic_mutation_writes_standby_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            state_path = os.path.join(tmp, "guard.state")
            ready_path = os.path.join(tmp, "ready.json")
            lock_path = os.path.join(tmp, "guard.lock")
            log_path = os.path.join(tmp, "guard.jsonl")
            Path(state_path).write_text("paused 85 1700000000\n", encoding="utf-8")

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                ready_file=ready_path,
                env={ENV_OPT_IN: "1"},
                install_signals=True,
            )

            sigterm_handler_in_probe = []

            def probe_and_signal(*args, **kwargs):
                sigterm_handler_in_probe.append(signal.getsignal(signal.SIGTERM))
                res = probe_power_supplies(*args, **kwargs)
                os.kill(os.getpid(), signal.SIGTERM)
                return res

            with mock.patch(
                "deck.lab.power_profile.battery_guard.probe_power_supplies",
                side_effect=probe_and_signal,
            ), mock.patch(
                "deck.lab.power_profile.probe.probe_cpufreq",
                side_effect=AssertionError("BatteryGuard.run must not probe cpufreq"),
            ), mock.patch(
                "deck.lab.power_profile.probe.probe_devfreq",
                side_effect=AssertionError("BatteryGuard.run must not probe devfreq"),
            ):
                res = guard.run()

            self.assertEqual(sigterm_handler_in_probe, [guard._on_signal])
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "signal_SIGTERM")
            self.assertEqual(res["cycles"], 0)
            self.assertIsNone(res["restored_pmic"])
            parts = Path(state_path).read_text(encoding="utf-8").strip().split()
            self.assertEqual(len(parts), 3)
            self.assertEqual(parts[0], "standby")
            self.assertEqual(parts[1], "85")
            self.assertTrue(parts[2].isdigit())
            self.assertFalse(Path(ready_path).exists())
            with SingleInstanceLock(lock_path):
                pass

    def test_ready_file_handshake_and_early_standby_guard_state_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            state_path = os.path.join(tmp, "guard.state")
            ready_path = os.path.join(tmp, "ready.json")
            lock_path = os.path.join(tmp, "guard.lock")
            log_path = os.path.join(tmp, "guard.jsonl")

            # 1. Healthy CLI --once with --ready-file writes ok JSON and preserves exit code 0
            env = os.environ.copy()
            env[ENV_OPT_IN] = "1"
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                    "--once",
                    "--sys-root",
                    str(sys_root),
                    "--lock-path",
                    lock_path,
                    "--guard-state-path",
                    state_path,
                    "--log-path",
                    log_path,
                    "--ready-file",
                    ready_path,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(cli_proc.returncode, 0)
            stdout_payload = json.loads(cli_proc.stdout)
            self.assertEqual(stdout_payload["status"], STATUS_OK)
            ready_payload = json.loads(Path(ready_path).read_text(encoding="utf-8"))
            self.assertEqual(ready_payload["status"], "ok")
            self.assertIsNone(ready_payload["reason"])
            self.assertEqual(ready_payload["mode"], "paused")
            self.assertIsInstance(ready_payload["pid"], int)

            # 2. STANDBY_SYSFS_UNAVAILABLE writes standby to guard.state and ready_file
            Path(state_path).write_text("off 85 1700000000\n", encoding="utf-8")
            Path(ready_path).unlink()
            guard_sysfs = BatteryGuard(
                sys_root=os.path.join(tmp, "missing_sys"),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                ready_file=ready_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_sysfs = guard_sysfs.run(once=True)
            self.assertEqual(res_sysfs["status"], STATUS_STANDBY)
            self.assertEqual(res_sysfs["reason"], STANDBY_SYSFS_UNAVAILABLE)
            self.assertEqual(Path(state_path).read_text(encoding="utf-8").split()[0], "standby")
            ready_sysfs = json.loads(Path(ready_path).read_text(encoding="utf-8"))
            self.assertEqual(ready_sysfs["status"], "standby")
            self.assertEqual(ready_sysfs["reason"], STANDBY_SYSFS_UNAVAILABLE)

            # 3. Lock STANDBY_WRITE_ERROR writes standby to guard.state and ready_file
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("x", encoding="utf-8")
            Path(state_path).write_text("off 85 1700000000\n", encoding="utf-8")
            Path(ready_path).unlink()
            guard_lock_err = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=str(blocker / "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                ready_file=ready_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_lock_err = guard_lock_err.run(once=True)
            self.assertEqual(res_lock_err["status"], STATUS_STANDBY)
            self.assertEqual(res_lock_err["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(Path(state_path).read_text(encoding="utf-8").split()[0], "standby")
            ready_lock_err = json.loads(Path(ready_path).read_text(encoding="utf-8"))
            self.assertEqual(ready_lock_err["status"], "standby")
            self.assertEqual(ready_lock_err["reason"], STANDBY_WRITE_ERROR)

            # 4. Empty power_supply probe writes standby to guard.state and ready_file
            Path(state_path).write_text("off 85 1700000000\n", encoding="utf-8")
            Path(ready_path).unlink()
            guard_probe = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                ready_file=ready_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.probe_power_supplies",
                return_value={"pmic_controls": {}},
            ):
                res_probe = guard_probe.run(once=True)
            self.assertEqual(res_probe["status"], STATUS_STANDBY)
            self.assertEqual(res_probe["reason"], STANDBY_NO_WRITABLE_PMIC)
            self.assertEqual(Path(state_path).read_text(encoding="utf-8").split()[0], "standby")
            ready_probe = json.loads(Path(ready_path).read_text(encoding="utf-8"))
            self.assertEqual(ready_probe["status"], "standby")
            self.assertEqual(ready_probe["reason"], STANDBY_NO_WRITABLE_PMIC)

            # 5. STANDBY_LOCK_CONTENTION writes ready_file but MUST NOT overwrite guard.state
            Path(state_path).write_text("paused 85 1700000000\n", encoding="utf-8")
            Path(ready_path).unlink()
            with SingleInstanceLock(lock_path):
                guard_busy = BatteryGuard(
                    sys_root=str(sys_root),
                    lock_path=lock_path,
                    guard_state_path=state_path,
                    log_path=log_path,
                    ready_file=ready_path,
                    env={ENV_OPT_IN: "1"},
                    install_signals=False,
                )
                res_busy = guard_busy.run(once=True)
            self.assertEqual(res_busy["status"], STATUS_STANDBY)
            self.assertEqual(res_busy["reason"], STANDBY_LOCK_CONTENTION)
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8"),
                "paused 85 1700000000\n",
            )
            ready_busy = json.loads(Path(ready_path).read_text(encoding="utf-8"))
            self.assertEqual(ready_busy["status"], "standby")
            self.assertEqual(ready_busy["reason"], STANDBY_LOCK_CONTENTION)


class TestDaemonLocksAndRuntimeDir(unittest.TestCase):
    def test_defaults_resolve_under_lab_runtime_dir_and_split_locks(self) -> None:
        self.assertEqual(DEFAULT_PROFILES_LOCK_NAME, "profiles.lock")
        self.assertEqual(DEFAULT_BATTERY_GUARD_LOCK_NAME, "battery_guard.lock")
        self.assertNotEqual(DEFAULT_PROFILES_LOCK_NAME, DEFAULT_BATTERY_GUARD_LOCK_NAME)
        self.assertNotEqual(DEFAULT_PROFILES_LOCK_PATH, DEFAULT_BATTERY_GUARD_LOCK_PATH)

        # When runtime root env is unset, defaults live under /data/local/lab/power_profile
        # rather than inside the source tree.
        if not os.environ.get(ENV_RUNTIME_ROOT):
            self.assertEqual(DEFAULT_OUT_DIR, "/data/local/lab/power_profile")
            self.assertEqual(
                DEFAULT_PROFILES_LOCK_PATH,
                "/data/local/lab/power_profile/profiles.lock",
            )
            self.assertEqual(
                DEFAULT_BATTERY_GUARD_LOCK_PATH,
                "/data/local/lab/power_profile/battery_guard.lock",
            )
            self.assertFalse(DEFAULT_OUT_DIR.startswith(str(PACKAGE_DIR)))

        # Unset env dict resolves to /data/local/lab/power_profile
        session_default = PowerProfileSession(
            profile="balanced",
            deadman_seconds=5.0,
            env={ENV_OPT_IN: "1"},
            install_signals=False,
        )
        guard_default = BatteryGuard(
            env={ENV_OPT_IN: "1"},
            install_signals=False,
        )
        self.assertEqual(session_default.out_dir, "/data/local/lab/power_profile")
        self.assertEqual(
            session_default.lock_path, "/data/local/lab/power_profile/profiles.lock"
        )
        self.assertEqual(guard_default.out_dir, "/data/local/lab/power_profile")
        self.assertEqual(
            guard_default.lock_path, "/data/local/lab/power_profile/battery_guard.lock"
        )

        # Setting ENV_RUNTIME_ROOT redirects default outputs and lockfiles
        with tempfile.TemporaryDirectory() as tmp:
            custom_env = {ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: tmp}
            expected_dir = os.path.join(tmp, "power_profile")
            session_env = PowerProfileSession(
                profile="balanced",
                deadman_seconds=5.0,
                env=custom_env,
                install_signals=False,
            )
            guard_env = BatteryGuard(
                env=custom_env,
                install_signals=False,
            )
            self.assertEqual(session_env.out_dir, expected_dir)
            self.assertEqual(
                session_env.lock_path,
                os.path.join(expected_dir, DEFAULT_PROFILES_LOCK_NAME),
            )
            self.assertEqual(
                session_env.snapshot_path,
                os.path.join(expected_dir, "baseline_snapshot.json"),
            )
            self.assertEqual(
                session_env.log_path,
                os.path.join(expected_dir, "profile_session.jsonl"),
            )
            self.assertEqual(guard_env.out_dir, expected_dir)
            self.assertEqual(
                guard_env.lock_path,
                os.path.join(expected_dir, DEFAULT_BATTERY_GUARD_LOCK_NAME),
            )
            self.assertEqual(
                guard_env.log_path,
                os.path.join(expected_dir, "battery_guard.jsonl"),
            )

    def test_profiles_and_battery_guard_run_concurrently_while_duplicates_contend(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            runtime_root = os.path.join(tmp, "runtime_root")
            expected_out_dir = os.path.join(runtime_root, "power_profile")
            profiles_lock = os.path.join(expected_out_dir, DEFAULT_PROFILES_LOCK_NAME)
            guard_lock = os.path.join(
                expected_out_dir, DEFAULT_BATTERY_GUARD_LOCK_NAME
            )
            state_path = os.path.join(tmp, "guard.state")
            cpu0_gov = sys_root / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
            pmic_ctrl = sys_root / "class/power_supply/battery/charging_enabled"

            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            env[ENV_RUNTIME_ROOT] = runtime_root

            prof_proc = subprocess.Popen(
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
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            guard_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                    "--interval",
                    "0.1",
                    "--sys-root",
                    str(sys_root),
                    "--guard-state-path",
                    state_path,
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # Wait until both daemons have applied their controls and hold separate locks
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if (
                        cpu0_gov.read_text(encoding="utf-8").strip() == "powersave"
                        and pmic_ctrl.read_text(encoding="utf-8").strip() == "0"
                        and is_lock_held(profiles_lock)
                        and is_lock_held(guard_lock)
                    ):
                        break
                    time.sleep(0.05)

                self.assertTrue(
                    os.path.isdir(expected_out_dir),
                    "lab_runtime_dir should be created on demand",
                )
                self.assertTrue(is_lock_held(profiles_lock))
                self.assertTrue(is_lock_held(guard_lock))
                self.assertEqual(
                    cpu0_gov.read_text(encoding="utf-8").strip(), "powersave"
                )
                self.assertEqual(pmic_ctrl.read_text(encoding="utf-8").strip(), "0")

                # A second profiles.py instance must still contend on profiles.lock
                dup_prof = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                        "--profile",
                        "balanced",
                        "--deadman-seconds",
                        "5",
                        "--sys-root",
                        str(sys_root),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(dup_prof.returncode, 0)
                dup_prof_payload = json.loads(dup_prof.stdout)
                self.assertEqual(dup_prof_payload["status"], STATUS_STANDBY)
                self.assertEqual(dup_prof_payload["reason"], STANDBY_LOCK_CONTENTION)

                # A second battery_guard.py instance must still contend on battery_guard.lock
                dup_guard = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                        "--once",
                        "--sys-root",
                        str(sys_root),
                        "--guard-state-path",
                        state_path,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                self.assertEqual(dup_guard.returncode, 0)
                dup_guard_payload = json.loads(dup_guard.stdout)
                self.assertEqual(dup_guard_payload["status"], STATUS_STANDBY)
                self.assertEqual(dup_guard_payload["reason"], STANDBY_LOCK_CONTENTION)

                # Terminate both cleanly and verify both succeeded without lock contention
                prof_proc.send_signal(signal.SIGTERM)
                guard_proc.send_signal(signal.SIGTERM)
                prof_out, _ = prof_proc.communicate(timeout=5.0)
                guard_out, _ = guard_proc.communicate(timeout=5.0)

                self.assertEqual(prof_proc.returncode, 0)
                self.assertEqual(guard_proc.returncode, 0)
                prof_payload = json.loads(prof_out)
                guard_payload = json.loads(guard_out)
                self.assertEqual(prof_payload["status"], STATUS_OK)
                self.assertEqual(guard_payload["status"], STATUS_OK)
                self.assertEqual(
                    prof_payload["snapshot_path"],
                    os.path.join(expected_out_dir, "baseline_snapshot.json"),
                )
                self.assertEqual(
                    prof_payload["log_path"],
                    os.path.join(expected_out_dir, "profile_session.jsonl"),
                )
                self.assertTrue(
                    os.path.isfile(
                        os.path.join(expected_out_dir, "battery_guard.jsonl")
                    )
                )
            finally:
                for p in (prof_proc, guard_proc):
                    if p.poll() is None:
                        p.kill()
                        p.wait()

    def test_cli_out_dir_and_lock_path_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys", capacity="82")
            custom_out = os.path.join(tmp, "custom_out")
            explicit_lock = os.path.join(tmp, "explicit.lock")
            state_path = os.path.join(tmp, "guard.state")
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"

            # profiles.py --out-dir places snapshot, log, and profiles.lock in custom_out
            prof_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                    "--profile",
                    "recon_low_heat",
                    "--deadman-seconds",
                    "5",
                    "--duration-seconds",
                    "0.05",
                    "--interval",
                    "0.05",
                    "--sys-root",
                    str(sys_root),
                    "--out-dir",
                    custom_out,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(prof_proc.returncode, 0)
            prof_payload = json.loads(prof_proc.stdout)
            self.assertEqual(prof_payload["status"], STATUS_OK)
            self.assertTrue(
                os.path.isfile(os.path.join(custom_out, DEFAULT_PROFILES_LOCK_NAME))
            )
            self.assertEqual(
                prof_payload["snapshot_path"],
                os.path.join(custom_out, "baseline_snapshot.json"),
            )

            # battery_guard.py --out-dir + explicit --lock-path honors explicit lock
            guard_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                    "--once",
                    "--sys-root",
                    str(sys_root),
                    "--out-dir",
                    custom_out,
                    "--lock-path",
                    explicit_lock,
                    "--guard-state-path",
                    state_path,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(guard_proc.returncode, 0)
            guard_payload = json.loads(guard_proc.stdout)
            self.assertEqual(guard_payload["status"], STATUS_OK)
            self.assertTrue(os.path.isfile(explicit_lock))
            self.assertFalse(
                os.path.exists(
                    os.path.join(custom_out, DEFAULT_BATTERY_GUARD_LOCK_NAME)
                )
            )
            self.assertTrue(
                os.path.isfile(os.path.join(custom_out, "battery_guard.jsonl"))
            )


class TestFiniteTimingValidation(unittest.TestCase):
    NON_FINITE_FLOATS = (float("inf"), float("-inf"), float("nan"))
    NON_FINITE_CLI_ARGS = ("inf", "-inf", "nan")

    def test_validate_finite_seconds_helper(self) -> None:
        self.assertEqual(validate_finite_seconds(5, "x"), 5.0)
        self.assertEqual(validate_finite_seconds(0.0, "x"), 0.0)
        self.assertEqual(validate_finite_seconds(-1.5, "x"), -1.5)
        self.assertEqual(
            validate_finite_seconds(0.25, "x", strictly_positive=True), 0.25
        )
        for bad in self.NON_FINITE_FLOATS:
            with self.assertRaises(ValueError):
                validate_finite_seconds(bad, "x")
            with self.assertRaises(ValueError):
                validate_finite_seconds(bad, "x", strictly_positive=True)
        for non_pos in (0.0, -1.0):
            with self.assertRaises(ValueError):
                validate_finite_seconds(non_pos, "x", strictly_positive=True)

    def test_power_profile_session_rejects_non_finite_timings_with_zero_writes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "profiles.lock"
            snapshot_path = out_dir / "baseline_snapshot.json"
            log_path = out_dir / "profile_session.jsonl"
            writes: list[tuple[str, str]] = []

            def tracking_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            # Constructor rejects non-finite deadman_seconds and interval_seconds
            for bad in (*self.NON_FINITE_FLOATS, 0.0, -5.0):
                with self.assertRaises(ValueError):
                    PowerProfileSession(
                        profile="burst",
                        deadman_seconds=bad,
                        sys_root=str(sys_root),
                        out_dir=str(out_dir),
                        lock_path=str(lock_path),
                        snapshot_path=str(snapshot_path),
                        log_path=str(log_path),
                        env={ENV_OPT_IN: "1"},
                        write_fn=tracking_write,
                        install_signals=False,
                    )

            for bad in self.NON_FINITE_FLOATS:
                with self.assertRaises(ValueError):
                    PowerProfileSession(
                        profile="burst",
                        deadman_seconds=5.0,
                        interval_seconds=bad,
                        sys_root=str(sys_root),
                        out_dir=str(out_dir),
                        lock_path=str(lock_path),
                        snapshot_path=str(snapshot_path),
                        log_path=str(log_path),
                        env={ENV_OPT_IN: "1"},
                        write_fn=tracking_write,
                        install_signals=False,
                    )

            # run() rejects non-finite duration_seconds before lock, snapshot, or sysfs writes
            session = PowerProfileSession(
                profile="burst",
                deadman_seconds=5.0,
                interval_seconds=0.1,
                sys_root=str(sys_root),
                out_dir=str(out_dir),
                lock_path=str(lock_path),
                snapshot_path=str(snapshot_path),
                log_path=str(log_path),
                env={ENV_OPT_IN: "1"},
                write_fn=tracking_write,
                install_signals=False,
            )
            for bad in self.NON_FINITE_FLOATS:
                with self.assertRaises(ValueError):
                    session.run(duration_seconds=bad)

            self.assertEqual(writes, [])
            self.assertFalse(lock_path.exists())
            self.assertFalse(snapshot_path.exists())
            self.assertEqual(
                (
                    sys_root
                    / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
                ).read_text(encoding="utf-8").strip(),
                "interactive",
            )

    def test_battery_guard_rejects_non_finite_timings_with_zero_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys", capacity="85")
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "battery_guard.lock"
            guard_state = out_dir / "guard.state"
            log_path = out_dir / "battery_guard.jsonl"
            writes: list[tuple[str, str]] = []

            def tracking_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            for bad in self.NON_FINITE_FLOATS:
                with self.assertRaises(ValueError):
                    BatteryGuard(
                        interval_seconds=bad,
                        sys_root=str(sys_root),
                        out_dir=str(out_dir),
                        lock_path=str(lock_path),
                        guard_state_path=str(guard_state),
                        log_path=str(log_path),
                        env={ENV_OPT_IN: "1"},
                        write_fn=tracking_write,
                        install_signals=False,
                    )

            guard = BatteryGuard(
                interval_seconds=0.1,
                sys_root=str(sys_root),
                out_dir=str(out_dir),
                lock_path=str(lock_path),
                guard_state_path=str(guard_state),
                log_path=str(log_path),
                env={ENV_OPT_IN: "1"},
                write_fn=tracking_write,
                install_signals=False,
            )
            for bad in self.NON_FINITE_FLOATS:
                with self.assertRaises(ValueError):
                    guard.run(duration_seconds=bad)

            self.assertEqual(writes, [])
            self.assertFalse(lock_path.exists())
            self.assertFalse(guard_state.exists())
            self.assertEqual(
                (
                    sys_root / "class/power_supply/battery/charging_enabled"
                ).read_text(encoding="utf-8").strip(),
                "1",
            )

    def test_run_benchmark_rejects_non_finite_timings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            log_path = Path(tmp) / "benchmark.jsonl"

            for env in ({ENV_OPT_IN: "1"}, {}):
                for bad in self.NON_FINITE_FLOATS:
                    with self.assertRaises(ValueError):
                        run_benchmark(
                            duration_seconds=bad,
                            interval_seconds=0.1,
                            sys_root=str(sys_root),
                            log_path=str(log_path),
                            env=env,
                        )
                    with self.assertRaises(ValueError):
                        run_benchmark(
                            duration_seconds=0.1,
                            interval_seconds=bad,
                            sys_root=str(sys_root),
                            log_path=str(log_path),
                            env=env,
                        )

            self.assertFalse(log_path.exists())

    def test_cli_rejects_non_finite_timings_with_exit_code_2_and_standby_json(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys", capacity="85")
            out_dir = Path(tmp) / "out"
            guard_state = out_dir / "guard.state"
            env_enabled = dict(os.environ)
            env_enabled[ENV_OPT_IN] = "1"
            env_disabled = {k: v for k, v in os.environ.items() if k != ENV_OPT_IN}

            # profiles.py --deadman-seconds
            for bad in (*self.NON_FINITE_CLI_ARGS, "0", "-1"):
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                        "--profile",
                        "burst",
                        f"--deadman-seconds={bad}",
                        "--sys-root",
                        str(sys_root),
                        "--out-dir",
                        str(out_dir),
                    ],
                    env=env_enabled,
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                )
                self.assertEqual(proc.returncode, 2, f"deadman={bad}: {proc.stdout} {proc.stderr}")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["status"], STATUS_STANDBY)
                self.assertEqual(payload["reason"], "invalid_deadman_seconds")

            # profiles.py --interval and --duration-seconds
            for flag in ("--interval", "--duration-seconds"):
                for bad in self.NON_FINITE_CLI_ARGS:
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "deck/lab/power_profile/profiles.py"),
                            "--profile",
                            "burst",
                            "--deadman-seconds",
                            "5",
                            f"{flag}={bad}",
                            "--sys-root",
                            str(sys_root),
                            "--out-dir",
                            str(out_dir),
                        ],
                        env=env_enabled,
                        capture_output=True,
                        text=True,
                        timeout=10.0,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2, f"{flag}={bad}: {proc.stdout} {proc.stderr}")
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload["status"], STATUS_STANDBY)

            # battery_guard.py --interval and --duration-seconds
            for flag in ("--interval", "--duration-seconds"):
                for bad in self.NON_FINITE_CLI_ARGS:
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                            f"{flag}={bad}",
                            "--sys-root",
                            str(sys_root),
                            "--out-dir",
                            str(out_dir),
                            "--guard-state-path",
                            str(guard_state),
                        ],
                        env=env_enabled,
                        capture_output=True,
                        text=True,
                        timeout=10.0,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2, f"guard {flag}={bad}: {proc.stdout} {proc.stderr}")
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload["status"], STATUS_STANDBY)

            # probe.py --benchmark-seconds and --interval (both opt-in enabled & disabled)
            for env_case in (env_enabled, env_disabled):
                for flag in ("--benchmark-seconds", "--interval"):
                    for bad in self.NON_FINITE_CLI_ARGS:
                        proc = subprocess.run(
                            [
                                sys.executable,
                                str(REPO_ROOT / "deck/lab/power_profile/probe.py"),
                                f"{flag}={bad}",
                                "--sys-root",
                                str(sys_root),
                            ],
                            env=env_case,
                            capture_output=True,
                            text=True,
                            timeout=10.0,
                            check=False,
                        )
                        self.assertEqual(
                            proc.returncode,
                            2,
                            f"probe {flag}={bad}: {proc.stdout} {proc.stderr}",
                        )
                        payload = json.loads(proc.stdout)
                        self.assertEqual(payload["status"], STATUS_STANDBY)

            # Confirm zero sysfs writes and no lock/snapshot/guard.state files created
            self.assertFalse(out_dir.exists())
            self.assertEqual(
                (
                    sys_root
                    / "devices/system/cpu/cpu0/cpufreq/scaling_governor"
                ).read_text(encoding="utf-8").strip(),
                "interactive",
            )
            self.assertEqual(
                (
                    sys_root / "class/power_supply/battery/charging_enabled"
                ).read_text(encoding="utf-8").strip(),
                "1",
            )


class TestThermalAndUsbTelemetry(unittest.TestCase):
    def test_read_battery_telemetry_parses_temp_c_and_degrades_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            temp_file = sys_root / "class/power_supply/battery/temp"

            for raw_temp, expected_c in [
                ("315", 31.5),
                ("450", 45.0),
                ("0", 0.0),
                ("-50", -5.0),
                ("nan", None),
                ("", None),
                ("31.5", None),
            ]:
                with self.subTest(raw_temp=raw_temp):
                    os.chmod(temp_file, 0o644)
                    temp_file.write_text(f"{raw_temp}\n", encoding="utf-8")
                    os.chmod(temp_file, 0o444)
                    bat = read_battery_telemetry(str(sys_root))
                    self.assertEqual(bat["temp"], raw_temp)
                    self.assertEqual(bat["temp_c"], expected_c)

            # Missing temp file -> None without fabrication
            os.unlink(temp_file)
            bat_missing = read_battery_telemetry(str(sys_root))
            self.assertIsNone(bat_missing["temp"])
            self.assertIsNone(bat_missing["temp_c"])

    def test_read_usb_telemetry_reads_flags_without_fabrication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            usb_dir = sys_root / "class/power_supply/usb"
            online_file = usb_dir / "online"
            present_file = usb_dir / "present"

            # Connected (default synthetic sysfs: online=1, present=1)
            usb = read_usb_telemetry(str(sys_root))
            self.assertEqual(usb["online"], "1")
            self.assertEqual(usb["present"], "1")
            self.assertEqual(usb["usb_online"], 1)
            self.assertEqual(usb["usb_present"], 1)
            self.assertFalse(usb["disconnected"])

            # Disconnected (online=0, present=0)
            for path, val in ((online_file, "0"), (present_file, "0")):
                os.chmod(path, 0o644)
                path.write_text(f"{val}\n", encoding="utf-8")
                os.chmod(path, 0o444)
            usb_off = read_usb_telemetry(str(sys_root))
            self.assertEqual(usb_off["usb_online"], 0)
            self.assertEqual(usb_off["usb_present"], 0)
            self.assertTrue(usb_off["disconnected"])

            # Partial (online=0, present=1) -> NOT confirmed disconnected
            os.chmod(present_file, 0o644)
            present_file.write_text("1\n", encoding="utf-8")
            os.chmod(present_file, 0o444)
            usb_partial = read_usb_telemetry(str(sys_root))
            self.assertEqual(usb_partial["usb_online"], 0)
            self.assertEqual(usb_partial["usb_present"], 1)
            self.assertFalse(usb_partial["disconnected"])

            # Invalid / missing sysfs files -> None, disconnected=False
            os.chmod(online_file, 0o644)
            online_file.write_text("bogus\n", encoding="utf-8")
            os.unlink(present_file)
            usb_bad = read_usb_telemetry(str(sys_root))
            self.assertIsNone(usb_bad["usb_online"])
            self.assertIsNone(usb_bad["usb_present"])
            self.assertFalse(usb_bad["disconnected"])


class TestThermalHysteresisAndUsbSafeguards(unittest.TestCase):
    def test_evaluate_hysteresis_thermal_boundaries(self) -> None:
        # At or above cutoff pauses even when capacity <= low_pct
        self.assertEqual(
            evaluate_hysteresis_decision(
                20, "charging", temp_c=45.0, max_temp_c=45.0, resume_temp_c=40.0
            ),
            ("paused", "thermal_cutoff"),
        )
        self.assertEqual(
            evaluate_hysteresis(
                20, "charging", temp_c=48.5, max_temp_c=45.0, resume_temp_c=40.0
            ),
            "paused",
        )
        # In cooldown band (40.0 < temp_c < 45.0), holds paused even at low SoC
        self.assertEqual(
            evaluate_hysteresis_decision(
                20, "paused", temp_c=40.1, max_temp_c=45.0, resume_temp_c=40.0
            ),
            ("paused", "thermal_cooldown_hold"),
        )
        # At or below resume threshold, resumes normal SoC hysteresis
        self.assertEqual(
            evaluate_hysteresis_decision(
                20, "paused", temp_c=40.0, max_temp_c=45.0, resume_temp_c=40.0
            ),
            ("charging", "capacity_low_resume"),
        )
        # While already charging in cooldown band (< max_temp_c), keeps charging
        self.assertEqual(
            evaluate_hysteresis_decision(
                55, "charging", temp_c=42.5, max_temp_c=45.0, resume_temp_c=40.0
            ),
            ("charging", "hysteresis_hold"),
        )
        # Missing temp_c degrades cleanly to capacity-only hysteresis
        self.assertEqual(
            evaluate_hysteresis_decision(35, "paused", temp_c=None),
            ("charging", "capacity_low_resume"),
        )

        # Invalid thermal thresholds raise ValueError
        for bad_max, bad_res in [
            (40.0, 40.0),
            (38.0, 40.0),
            (float("nan"), 40.0),
            (45.0, float("inf")),
            (True, 40.0),
        ]:
            with self.subTest(max_temp_c=bad_max, resume_temp_c=bad_res):
                with self.assertRaises(ValueError):
                    evaluate_hysteresis(
                        50,
                        "charging",
                        temp_c=35.0,
                        max_temp_c=bad_max,  # type: ignore[arg-type]
                        resume_temp_c=bad_res,  # type: ignore[arg-type]
                    )

    def test_battery_guard_thermal_cutoff_cooldown_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="35",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "battery_guard.jsonl")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                Path(path).write_text(value, encoding="utf-8")
                return True, None

            # Sequence: cool (35C) -> hot (45.0C, pause) -> cooling (42.0C, hold) -> cooled (40.0C, resume)
            telemetry_seq = [
                {"capacity": "35", "capacity_pct": 35, "temp": "350", "temp_c": 35.0, "mW": 1800},
                {"capacity": "35", "capacity_pct": 35, "temp": "450", "temp_c": 45.0, "mW": 1800},
                {"capacity": "35", "capacity_pct": 35, "temp": "420", "temp_c": 42.0, "mW": 0},
                {"capacity": "35", "capacity_pct": 35, "temp": "400", "temp_c": 40.0, "mW": 0},
            ]

            guard = BatteryGuard(
                low_pct=40,
                high_pct=80,
                max_temp_c=45.0,
                resume_temp_c=40.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=telemetry_seq,
            ):
                res = guard.run(max_cycles=4, restore_on_exit=False)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["cycles"], 4)
            self.assertEqual(res["final_mode"], "charging")
            # Writes: cycle 0 ("1"), cycle 1 thermal cutoff ("0"), cycle 3 thermal resume ("1")
            self.assertEqual([v for _, v in writes], ["1", "0", "1"])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")

            ticks = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(ticks), 4)
            self.assertEqual(
                [(t["mode"], t["reason"], t["temp_c"]) for t in ticks],
                [
                    ("charging", "capacity_low_resume", 35.0),
                    ("paused", "thermal_cutoff", 45.0),
                    ("paused", "thermal_cooldown_hold", 42.0),
                    ("charging", "capacity_low_resume", 40.0),
                ],
            )
            for tick in ticks:
                self.assertEqual(tick["usb_online"], 1)
                self.assertEqual(tick["usb_present"], 1)
                self.assertFalse(tick["pmic_write_skipped"])

            state_tokens = Path(state_path).read_text(encoding="utf-8").split()
            self.assertEqual(len(state_tokens), 3)
            self.assertEqual(state_tokens[:2], ["off", "35"])
            self.assertTrue(state_tokens[2].isdigit())

            # Single-cycle thermal cutoff writes 'paused <cap> <ts>' to guard.state
            temp_file = sys_root / "class/power_supply/battery/temp"
            os.chmod(temp_file, 0o644)
            temp_file.write_text("455\n", encoding="utf-8")
            os.chmod(temp_file, 0o444)
            res_once = guard.run(once=True)
            self.assertEqual(res_once["status"], STATUS_OK)
            self.assertEqual(res_once["final_mode"], "paused")
            paused_tokens = Path(state_path).read_text(encoding="utf-8").split()
            self.assertEqual(len(paused_tokens), 3)
            self.assertEqual(paused_tokens[:2], ["paused", "35"])
            self.assertTrue(paused_tokens[2].isdigit())

    def test_battery_guard_usb_disconnect_skips_pmic_writes_and_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            usb_dir = sys_root / "class/power_supply/usb"
            for name in ("online", "present"):
                p = usb_dir / name
                os.chmod(p, 0o644)
                p.write_text("0\n", encoding="utf-8")
                os.chmod(p, 0o444)

            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "battery_guard.jsonl")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                Path(path).write_text(value, encoding="utf-8")
                return True, None

            # 1. Pure unplugged run: zero PMIC writes even though capacity=85% >= high_pct
            guard_unplugged = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            res_off = guard_unplugged.run(once=True)
            self.assertEqual(res_off["status"], STATUS_OK)
            self.assertEqual(res_off["final_mode"], "usb_disconnected")
            self.assertEqual(writes, [])
            state_tokens = Path(state_path).read_text(encoding="utf-8").split()
            self.assertEqual(len(state_tokens), 3)
            self.assertEqual(state_tokens[:2], ["usb_disconnected", "85"])
            self.assertTrue(state_tokens[2].isdigit())

            tick = json.loads(Path(log_path).read_text(encoding="utf-8").strip())
            self.assertEqual(tick["mode"], "usb_disconnected")
            self.assertEqual(tick["reason"], "usb_disconnected")
            self.assertEqual(tick["usb_online"], 0)
            self.assertEqual(tick["usb_present"], 0)
            self.assertEqual(tick["temp_c"], 31.5)
            self.assertTrue(tick["pmic_write_skipped"])

            # 2. Disconnect -> reconnect transition resumes normal hysteresis
            log_path2 = os.path.join(tmp, "battery_guard_reconnect.jsonl")
            writes.clear()
            usb_seq = [
                {"usb_online": 0, "usb_present": 0, "disconnected": True},
                {"usb_online": 1, "usb_present": 1, "disconnected": False},
            ]
            guard_reconnect = BatteryGuard(
                low_pct=40,
                high_pct=80,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard2.lock"),
                guard_state_path=state_path,
                log_path=log_path2,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_usb_telemetry",
                side_effect=usb_seq,
            ):
                res_re = guard_reconnect.run(max_cycles=2, restore_on_exit=False)

            self.assertEqual(res_re["status"], STATUS_OK)
            self.assertEqual(res_re["final_mode"], "paused")
            # Only cycle 1 (when USB returned) wrote PMIC pause value "0"
            self.assertEqual([v for _, v in writes], ["0"])
            ticks2 = [
                json.loads(line)
                for line in Path(log_path2).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(
                [(t["mode"], t["pmic_write_skipped"]) for t in ticks2],
                [("usb_disconnected", True), ("paused", False)],
            )

    def test_battery_guard_missing_temp_and_usb_sysfs_degrades_safely(self) -> None:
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

            log_path = os.path.join(tmp, "battery_guard.jsonl")
            state_path = os.path.join(tmp, "guard.state")
            guard = BatteryGuard(
                interval_seconds=0.05,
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
            tick = json.loads(Path(log_path).read_text(encoding="utf-8").strip())
            self.assertIsNone(tick["temp_c"])
            self.assertIsNone(tick["usb_online"])
            self.assertIsNone(tick["usb_present"])
            self.assertFalse(tick["pmic_write_skipped"])

    def test_battery_guard_cli_rejects_invalid_thermal_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                    "--max-temp-c",
                    "38.0",
                    "--resume-temp-c",
                    "40.0",
                    "--sys-root",
                    str(sys_root),
                    "--once",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], STATUS_STANDBY)


class TestPowerProfileGraduationGates(unittest.TestCase):
    def _write_valid_artifacts(self, out_dir: Path) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "capability_manifest.json").write_text(
            json.dumps({"stage": "stage1_probe", "status": "OK", "reason": "probe_complete"}),
            encoding="utf-8",
        )
        (out_dir / "baseline_benchmark.jsonl").write_text(
            json.dumps(
                {
                    "event": "baseline_sample",
                    "sample_index": 0,
                    "mW": -1800,
                    "max_temp_c": 41.5,
                    "thermal_zones": [{"zone": "tsens_tz_sensor0", "c": 41.5}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (out_dir / "profile_session.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"event": "profile_applied", "profile": "recon_low_heat"}),
                    json.dumps(
                        {
                            "event": "baseline_restored",
                            "profile": "recon_low_heat",
                            "restored_count": 4,
                            "error_count": 0,
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (out_dir / "battery_guard.jsonl").write_text(
            json.dumps(
                {
                    "event": "guard_tick",
                    "cycle": 0,
                    "mode": "charging",
                    "reason": "hysteresis_hold",
                    "capacity_pct": 65,
                    "temp_c": 31.5,
                    "usb_online": 1,
                    "usb_present": 1,
                    "guard_state_written": True,
                    "guard_state_error": None,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (out_dir / "latest_soak.json").write_text(
            json.dumps(
                {
                    "status": "PASS",
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 210.5,
                    "new_oom_events": [],
                }
            ),
            encoding="utf-8",
        )

    def test_missing_artifacts_returns_pending_and_exit_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "empty_out"
            out_dir.mkdir()
            report = evaluate_all_gates(out_dir)
            self.assertFalse(report["graduation_ready"])
            statuses = [g["status"] for g in report["gates"]]
            self.assertEqual(statuses, ["PENDING", "PENDING", "PENDING", "BLOCKED"])
            self.assertEqual(report["gates"][3]["name"], "production_promotion")
            self.assertEqual(
                report["gates"][3]["targets"],
                ["deck/deck_server.py", "boot/99-deck.sh"],
            )

            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/gates.py"),
                    "--out-dir",
                    str(out_dir),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            cli_report = json.loads(proc.stdout)
            self.assertFalse(cli_report["graduation_ready"])
            self.assertEqual(cli_report["gates"][3]["status"], "BLOCKED")

    def test_valid_artifacts_pass_all_gates_and_exit_code_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "valid_out"
            self._write_valid_artifacts(out_dir)

            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/gates.py"),
                    "--out-dir",
                    str(out_dir),
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["graduation_ready"])
            self.assertEqual(
                [g["status"] for g in report["gates"]],
                ["PASS", "PASS", "PASS", "READY"],
            )
            self.assertEqual(report["gates"][3]["name"], "production_promotion")
            self.assertEqual(
                report["gates"][3]["targets"],
                ["deck/deck_server.py", "boot/99-deck.sh"],
            )

    def test_gate_1_failure_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "g1"
            self._write_valid_artifacts(out_dir)

            # Manifest STANDBY -> FAIL
            (out_dir / "capability_manifest.json").write_text(
                json.dumps({"status": "STANDBY", "reason": "STANDBY_SYSFS_UNAVAILABLE"}),
                encoding="utf-8",
            )
            g1 = evaluate_gate_1(out_dir)
            self.assertEqual(g1["status"], "FAIL")
            self.assertIn("STANDBY", g1["reason"])

            # Restore OK manifest, remove real mW and thermal samples -> FAIL
            (out_dir / "capability_manifest.json").write_text(
                json.dumps({"status": "OK"}), encoding="utf-8"
            )
            (out_dir / "baseline_benchmark.jsonl").write_text(
                json.dumps({"event": "baseline_sample", "mW": None, "max_temp_c": None}) + "\n",
                encoding="utf-8",
            )
            g1_null = evaluate_gate_1(out_dir)
            self.assertEqual(g1_null["status"], "FAIL")
            self.assertIn("mW", g1_null["reason"])
            self.assertIn("thermal", g1_null["reason"])

    def test_gate_2_failure_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "g2"
            self._write_valid_artifacts(out_dir)

            # Baseline restoration error_count > 0 -> FAIL
            (out_dir / "profile_session.jsonl").write_text(
                json.dumps({"event": "baseline_restored", "restored_count": 2, "error_count": 1})
                + "\n",
                encoding="utf-8",
            )
            g2_err = evaluate_gate_2(out_dir)
            self.assertEqual(g2_err["status"], "FAIL")

            # Restore clean profile_session, omit thermal/USB from battery_guard.jsonl -> FAIL
            self._write_valid_artifacts(out_dir)
            (out_dir / "battery_guard.jsonl").write_text(
                json.dumps(
                    {
                        "event": "guard_tick",
                        "cycle": 0,
                        "mode": "charging",
                        "capacity_pct": 65,
                        "guard_state_written": True,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            g2_missing_fields = evaluate_gate_2(out_dir)
            self.assertEqual(g2_missing_fields["status"], "FAIL")
            self.assertIn("temp_c", g2_missing_fields["reason"])
            self.assertIn("usb_online", g2_missing_fields["reason"])

            # PMIC restore write error event -> FAIL
            self._write_valid_artifacts(out_dir)
            with open(out_dir / "battery_guard.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"event": "pmic_restore_error", "error": "EIO"}) + "\n")
            g2_write_err = evaluate_gate_2(out_dir)
            self.assertEqual(g2_write_err["status"], "FAIL")
            self.assertIn("write error", g2_write_err["reason"])

    def test_gate_3_soak_budget_failures_block_gate_4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "g3"
            self._write_valid_artifacts(out_dir)

            # RSS >= 350 MB -> FAIL and Gate 4 BLOCKED
            (out_dir / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "elapsed_sec": 1200.0,
                        "peak_total_rss_mb": 351.0,
                        "new_oom_events": [],
                    }
                ),
                encoding="utf-8",
            )
            report = evaluate_all_gates(out_dir)
            self.assertFalse(report["graduation_ready"])
            self.assertEqual(report["gates"][2]["status"], "FAIL")
            self.assertEqual(report["gates"][3]["status"], "BLOCKED")

            # OOM event -> FAIL
            (out_dir / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "elapsed_sec": 1200.0,
                        "peak_total_rss_mb": 200.0,
                        "new_oom_events": ["Out of memory: Killed process 1234"],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(evaluate_gate_3(out_dir)["status"], "FAIL")

    def test_end_to_end_stage1_stage2_and_soak_pass_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(Path(tmp) / "sys")
            out_dir = Path(tmp) / "runtime_out"
            out_dir.mkdir()
            env = {ENV_OPT_IN: "1"}

            # Stage 1: probe + benchmark
            manifest = run_capability_probe(
                sys_root=str(sys_root),
                env=env,
                manifest_out=str(out_dir / "capability_manifest.json"),
            )
            self.assertEqual(manifest["status"], STATUS_OK)
            bench = run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                log_path=str(out_dir / "baseline_benchmark.jsonl"),
                env=env,
                max_samples=2,
            )
            self.assertEqual(bench["status"], STATUS_OK)

            # Stage 2: profile session + battery guard
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=str(out_dir),
                env=env,
                install_signals=False,
            )
            self.assertEqual(session.run(duration_seconds=0.08)["status"], STATUS_OK)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=str(out_dir),
                guard_state_path=str(out_dir / "guard.state"),
                env=env,
                install_signals=False,
            )
            self.assertEqual(guard.run(once=True)["status"], STATUS_OK)

            # Gate 3: valid soak artifact
            (out_dir / "latest_soak.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "elapsed_sec": 1205.0,
                        "peak_total_rss_mb": 240.0,
                        "new_oom_events": [],
                    }
                ),
                encoding="utf-8",
            )

            report = evaluate_all_gates(out_dir)
            self.assertTrue(report["graduation_ready"], report)
            self.assertEqual(
                [g["status"] for g in report["gates"]],
                ["PASS", "PASS", "PASS", "READY"],
            )


if __name__ == "__main__":
    unittest.main()
