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
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.power_profile import (
    DEFAULT_BATTERY_GUARD_LOCK_NAME,
    DEFAULT_BATTERY_GUARD_LOCK_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_PROFILES_LOCK_NAME,
    DEFAULT_PROFILES_LOCK_PATH,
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
from deck.lab.runtime import ENV_RUNTIME_ROOT, is_lock_held
from deck.lab.power_profile.battery_guard import (
    BatteryGuard,
    evaluate_hysteresis,
    format_guard_state,
)
from deck.lab.power_profile.io_utils import (
    SingleInstanceLock,
    check_battery_sysfs_available,
    check_sysfs_available,
    safe_write_text,
)
from deck.lab.power_profile.probe import (
    read_battery_telemetry,
    read_thermal_zones,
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


def _build_battery_only_sysfs(
    root: Path,
    *,
    pmic_attr: str = "charging_enabled",
    pmic_value: str = "1",
    pmic_mode: int = 0o644,
    capacity: str = "85",
    current_now: str = "-450000",
    voltage_now: str = "4000000",
) -> Path:
    """Create a battery-only fallback sysfs layout (no usb, cpufreq, devfreq, thermal, zram)."""
    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", f"{capacity}\n", 0o444)
    _write_node(bat / "voltage_now", f"{voltage_now}\n", 0o444)
    _write_node(bat / "current_now", f"{current_now}\n", 0o444)
    _write_node(bat / "temp", "315\n", 0o444)
    _write_node(bat / "status", "Charging\n", 0o444)
    _write_node(bat / "charge_full", "7000000\n", 0o444)
    if pmic_attr:
        _write_node(bat / pmic_attr, f"{pmic_value}\n", pmic_mode)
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

    def test_battery_sysfs_fallback_mounts_and_full_sysfs_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Battery-only tree (no usb, cpufreq, devfreq, thermal, zram)
            bat_sys = _build_battery_only_sysfs(Path(tmp) / "bat_sys", capacity="84")
            proc_dir = Path(tmp) / "proc"
            proc_dir.mkdir()
            bat_subpath = f"{bat_sys}/class/power_supply/battery"
            (proc_dir / "mounts").write_text(
                f"proc /proc proc rw,relatime 0 0\n"
                f"sysfs {bat_subpath} sysfs rw,relatime 0 0\n",
                encoding="utf-8",
            )

            # Full-sysfs check still rejects partial battery mount
            strict_status = check_sysfs_available(
                sys_root=str(bat_sys), proc_root=str(proc_dir)
            )
            self.assertFalse(strict_status["available"])
            self.assertEqual(strict_status["reason"], "sysfs_partial_mount_only")

            # Battery-sysfs check accepts battery bind mount
            fb_status = check_battery_sysfs_available(
                sys_root=str(bat_sys), proc_root=str(proc_dir)
            )
            self.assertTrue(fb_status["available"])
            self.assertTrue(fb_status["battery_fallback"])
            self.assertEqual(fb_status["reason"], "battery_sysfs_fallback")
            self.assertEqual(fb_status["battery_dir"], bat_subpath)

            # Ancestor subpaths (class/power_supply and class) are also accepted
            for ancestor in (
                f"{bat_sys}/class/power_supply",
                f"{bat_sys}/class",
            ):
                (proc_dir / "mounts").write_text(
                    f"sysfs {ancestor} sysfs rw,relatime 0 0\n", encoding="utf-8"
                )
                anc_status = check_battery_sysfs_available(
                    sys_root=str(bat_sys), proc_root=str(proc_dir)
                )
                self.assertTrue(anc_status["available"])
                self.assertTrue(anc_status["battery_fallback"])

            # Unrelated partial mount (e.g. class/thermal) is rejected
            (proc_dir / "mounts").write_text(
                f"sysfs {bat_sys}/class/thermal sysfs rw,relatime 0 0\n",
                encoding="utf-8",
            )
            unrelated_status = check_battery_sysfs_available(
                sys_root=str(bat_sys), proc_root=str(proc_dir)
            )
            self.assertFalse(unrelated_status["available"])
            self.assertFalse(unrelated_status["battery_fallback"])
            self.assertEqual(unrelated_status["reason"], "sysfs_partial_mount_only")

            # Restore battery-only mount for probe / session / benchmark checks
            (proc_dir / "mounts").write_text(
                f"sysfs {bat_subpath} sysfs rw,relatime 0 0\n", encoding="utf-8"
            )

            # Default run_capability_probe(allow_battery_fallback=False) still enters STANDBY
            strict_probe = run_capability_probe(
                sys_root=str(bat_sys),
                proc_root=str(proc_dir),
                env={ENV_OPT_IN: "1"},
            )
            self.assertEqual(strict_probe["status"], STATUS_STANDBY)
            self.assertEqual(strict_probe["reason"], STANDBY_SYSFS_UNAVAILABLE)

            # run_capability_probe(allow_battery_fallback=True) probes power_supply only
            fb_probe = run_capability_probe(
                sys_root=str(bat_sys),
                proc_root=str(proc_dir),
                env={ENV_OPT_IN: "1"},
                allow_battery_fallback=True,
            )
            self.assertEqual(fb_probe["status"], STATUS_OK)
            self.assertTrue(fb_probe["sysfs"]["battery_fallback"])
            self.assertFalse(fb_probe["cpufreq"]["present"])
            self.assertEqual(fb_probe["cpufreq"]["cpu_count"], 0)
            self.assertFalse(fb_probe["devfreq"]["present"])
            self.assertEqual(fb_probe["devfreq"]["verification_status"], VERIFY_UNVERIFIED)
            self.assertTrue(fb_probe["power_supply"]["battery_present"])
            self.assertFalse(fb_probe["power_supply"]["usb_present"])
            self.assertEqual(
                fb_probe["power_supply"]["pmic_controls"]["battery/charging_enabled"][
                    "verification_status"
                ],
                VERIFY_WRITABLE,
            )
            self.assertEqual(
                fb_probe["power_supply"]["pmic_controls"]["usb/input_suspend"][
                    "verification_status"
                ],
                VERIFY_MISSING,
            )
            self.assertEqual(fb_probe["thermal_zones"], [])
            self.assertIsNone(fb_probe["zram"])

            # PowerProfileSession and run_benchmark still reject partial battery mounts
            session = PowerProfileSession(
                profile="recon_low_heat",
                deadman_seconds=5.0,
                sys_root=str(bat_sys),
                proc_root=str(proc_dir),
                out_dir=os.path.join(tmp, "prof_out"),
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            session_res = session.run(duration_seconds=0.1)
            self.assertEqual(session_res["status"], STATUS_STANDBY)
            self.assertEqual(session_res["reason"], STANDBY_SYSFS_UNAVAILABLE)
            self.assertEqual(
                session_res["sysfs"]["reason"], "sysfs_partial_mount_only"
            )

            bench_res = run_benchmark(
                duration_seconds=0.1,
                interval_seconds=0.05,
                sys_root=str(bat_sys),
                proc_root=str(proc_dir),
                log_path=os.path.join(tmp, "bench.jsonl"),
                env={ENV_OPT_IN: "1"},
                max_samples=1,
            )
            self.assertEqual(bench_res["status"], STATUS_STANDBY)
            self.assertEqual(bench_res["reason"], STANDBY_SYSFS_UNAVAILABLE)

            # Even if sibling cpufreq/devfreq dirs exist on disk, battery fallback keeps them unavailable
            full_disk_sys = _build_synthetic_sysfs(Path(tmp) / "full_disk_sys")
            full_disk_bat = f"{full_disk_sys}/class/power_supply/battery"
            (proc_dir / "mounts").write_text(
                f"sysfs {full_disk_bat} sysfs rw,relatime 0 0\n", encoding="utf-8"
            )
            fb_probe2 = run_capability_probe(
                sys_root=str(full_disk_sys),
                proc_root=str(proc_dir),
                env={ENV_OPT_IN: "1"},
                allow_battery_fallback=True,
            )
            self.assertEqual(fb_probe2["status"], STATUS_OK)
            self.assertFalse(fb_probe2["cpufreq"]["present"])
            self.assertFalse(fb_probe2["devfreq"]["present"])
            self.assertEqual(fb_probe2["thermal_zones"], [])
            self.assertIsNone(fb_probe2["zram"])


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
                max_consecutive_errors=1,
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
                max_consecutive_errors=1,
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
                max_consecutive_errors=1,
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
                guard_state_path=os.path.join(tmp, "guard_exc2.state"),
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
            with SingleInstanceLock(lock_path2):
                pass

    def test_battery_only_bind_mount_startup_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bat_sys = _build_battery_only_sysfs(
                Path(tmp) / "bat_sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="86",
            )
            proc_dir = Path(tmp) / "proc"
            proc_dir.mkdir()
            bat_subpath = f"{bat_sys}/class/power_supply/battery"
            (proc_dir / "mounts").write_text(
                f"proc /proc proc rw,relatime 0 0\n"
                f"sysfs {bat_subpath} sysfs rw,relatime 0 0\n",
                encoding="utf-8",
            )
            ctrl_file = bat_sys / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "guard.jsonl")

            guard = BatteryGuard(
                sys_root=str(bat_sys),
                proc_root=str(proc_dir),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["pmic_control"]["key"], "battery/charging_enabled")
            self.assertEqual(res["final_mode"], "paused")
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "paused"
            )

            # CLI subprocess with --proc-root and --max-consecutive-errors
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck/lab/power_profile/battery_guard.py"),
                    "--once",
                    "--sys-root",
                    str(bat_sys),
                    "--proc-root",
                    str(proc_dir),
                    "--out-dir",
                    os.path.join(tmp, "cli_out"),
                    "--guard-state-path",
                    state_path,
                    "--max-consecutive-errors",
                    "4",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], STATUS_OK)
            self.assertEqual(payload["final_mode"], "paused")

    def test_transient_read_error_recovers_and_resets_counter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "guard.jsonl")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
                max_consecutive_errors=3,
            )
            # Cycle 0 ok -> 2 read errors -> cycle 1 ok (resets counter) -> 2 read errors -> cycle 2 ok
            readings = [
                {"capacity_pct": 85, "mW": -1500},
                {"capacity_pct": None, "mW": None},
                {"capacity_pct": None, "mW": None},
                {"capacity_pct": 84, "mW": -1500},
                {"capacity_pct": None, "mW": None},
                {"capacity_pct": None, "mW": None},
                {"capacity_pct": 83, "mW": -1500},
            ]
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=readings,
            ):
                res = guard.run(max_cycles=3)

            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["cycles"], 3)
            self.assertEqual(res["final_mode"], "paused")
            # Only paused at cycle 0 and restored on normal exit (never prematurely restored)
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            log_records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            err_records = [r for r in log_records if r.get("event") == "guard_error"]
            self.assertEqual(len(err_records), 4)
            self.assertEqual(
                [r["consecutive_errors"] for r in err_records], [1, 2, 1, 2]
            )
            self.assertTrue(
                all(r["error_type"] == "read_error" for r in err_records)
            )

    def test_transient_write_error_recovers_on_cycle0_and_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: cycle-0 write fails once transiently, retries and succeeds
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_c0",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            log_path = os.path.join(tmp, "guard_c0.jsonl")
            attempts = []

            def flaky_cycle0_write(path: str, value: str):
                attempts.append((path, value))
                if len(attempts) == 1:
                    return False, "OSError: transient EBUSY"
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard_c0.lock"),
                guard_state_path=os.path.join(tmp, "guard_c0.state"),
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=flaky_cycle0_write,
                install_signals=False,
                max_consecutive_errors=3,
            )
            res = guard.run(max_cycles=1)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["cycles"], 1)
            self.assertEqual(res["final_mode"], "paused")
            # Attempt 1 failed ("0"), attempt 2 succeeded ("0"), attempt 3 restored ("1")
            self.assertEqual(
                attempts,
                [(str(ctrl_file), "0"), (str(ctrl_file), "0"), (str(ctrl_file), "1")],
            )
            log_records = [
                json.loads(line)
                for line in Path(log_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            err_records = [r for r in log_records if r.get("event") == "guard_error"]
            self.assertEqual(len(err_records), 1)
            self.assertEqual(err_records[0]["error_type"], "write_error")
            self.assertEqual(err_records[0]["cycle"], 0)

            # Case 2: mode-transition write fails once transiently, retries and succeeds
            sys_root2 = _build_synthetic_sysfs(
                Path(tmp) / "sys_tr",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file2 = sys_root2 / "class/power_supply/battery/charging_enabled"
            attempts2 = []

            def flaky_transition_write(path: str, value: str):
                attempts2.append((path, value))
                if len(attempts2) == 2:
                    return False, "OSError: transient write error"
                return safe_write_text(path, value)

            guard2 = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root2),
                lock_path=os.path.join(tmp, "guard_tr.lock"),
                guard_state_path=os.path.join(tmp, "guard_tr.state"),
                log_path=os.path.join(tmp, "guard_tr.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=flaky_transition_write,
                install_signals=False,
                max_consecutive_errors=3,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=[
                    {"capacity_pct": 85, "mW": -1500},
                    {"capacity_pct": 35, "mW": -1500},
                    {"capacity_pct": 35, "mW": -1500},
                ],
            ):
                res2 = guard2.run(max_cycles=2)
            self.assertEqual(res2["status"], STATUS_OK)
            self.assertEqual(res2["cycles"], 2)
            self.assertEqual(res2["final_mode"], "charging")
            # Write 1: pause ("0"), Write 2: failed resume ("1"), Write 3: retried resume ("1"), Write 4: exit restore ("1")
            self.assertEqual(
                attempts2,
                [
                    (str(ctrl_file2), "0"),
                    (str(ctrl_file2), "1"),
                    (str(ctrl_file2), "1"),
                    (str(ctrl_file2), "1"),
                ],
            )

    def test_persistent_errors_enter_standby_after_max_consecutive_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Invalid max_consecutive_errors raises ValueError
            with self.assertRaises(ValueError):
                BatteryGuard(max_consecutive_errors=0, install_signals=False)

            # Case 1: 3 consecutive read errors -> STANDBY and restore baseline once
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys_r",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard_r.state")
            log_path = os.path.join(tmp, "guard_r.jsonl")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard_r.lock"),
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=[
                    {"capacity_pct": 85, "mW": -1500},
                    {"capacity_pct": None, "mW": None},
                    {"capacity_pct": None, "mW": None},
                    {"capacity_pct": None, "mW": None},
                ],
            ):
                res = guard.run()

            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_UNREADABLE_TELEMETRY)
            self.assertEqual(res["cycles"], 1)
            self.assertEqual(res["consecutive_errors"], 3)
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )

            # Case 2: 3 consecutive write errors -> STANDBY and restore baseline once
            sys_root2 = _build_synthetic_sysfs(
                Path(tmp) / "sys_w",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file2 = sys_root2 / "class/power_supply/battery/charging_enabled"
            state_path2 = os.path.join(tmp, "guard_w.state")
            writes2 = []

            def persistent_write_fail(path: str, value: str):
                writes2.append((path, value))
                if len(writes2) == 1:
                    return safe_write_text(path, value)
                if len(writes2) <= 4:
                    return False, "OSError: persistent write failure"
                return safe_write_text(path, value)

            guard2 = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root2),
                lock_path=os.path.join(tmp, "guard_w.lock"),
                guard_state_path=state_path2,
                log_path=os.path.join(tmp, "guard_w.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=persistent_write_fail,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=[
                    {"capacity_pct": 85, "mW": -1500},
                    {"capacity_pct": 35, "mW": -1500},
                    {"capacity_pct": 35, "mW": -1500},
                    {"capacity_pct": 35, "mW": -1500},
                ],
            ):
                res2 = guard2.run()

            self.assertEqual(res2["status"], STATUS_STANDBY)
            self.assertEqual(res2["reason"], STANDBY_WRITE_ERROR)
            self.assertEqual(res2["cycles"], 1)
            self.assertEqual(res2["consecutive_errors"], 3)
            # 1 pause write + 3 failed resume writes + 1 finally restore write
            self.assertEqual(
                writes2,
                [
                    (str(ctrl_file2), "0"),
                    (str(ctrl_file2), "1"),
                    (str(ctrl_file2), "1"),
                    (str(ctrl_file2), "1"),
                    (str(ctrl_file2), "1"),
                ],
            )
            self.assertEqual(ctrl_file2.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path2).read_text(encoding="utf-8").split()[0], "standby"
            )

    def test_sigterm_interrupts_retry_sleep_immediately_and_restores_once(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            sys_root = _build_synthetic_sysfs(
                Path(tmp) / "sys",
                pmic_attr="charging_enabled",
                pmic_value="1",
                capacity="85",
            )
            ctrl_file = sys_root / "class/power_supply/battery/charging_enabled"
            state_path = os.path.join(tmp, "guard.state")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return safe_write_text(path, value)

            # Cycle 0 succeeds with interval=0.05, then we bump interval_seconds=10.0
            # right before the transient error triggers retry sleep.
            guard = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                lock_path=os.path.join(tmp, "guard.lock"),
                guard_state_path=state_path,
                log_path=os.path.join(tmp, "guard.jsonl"),
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
                max_consecutive_errors=3,
            )
            calls = 0

            def fake_read(sys_root: str = "/sys"):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return {"capacity_pct": 85, "mW": -1500}
                guard.interval_seconds = 10.0
                timer = threading.Timer(
                    0.05, guard._on_signal, args=(signal.SIGTERM, None)
                )
                timer.daemon = True
                timer.start()
                return {"capacity_pct": None, "mW": None}

            t0 = time.monotonic()
            with mock.patch(
                "deck.lab.power_profile.battery_guard.read_battery_telemetry",
                side_effect=fake_read,
            ):
                res = guard.run()
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 2.0)
            self.assertEqual(res["status"], STATUS_OK)
            self.assertEqual(res["reason"], "signal_SIGTERM")
            self.assertEqual(writes, [(str(ctrl_file), "0"), (str(ctrl_file), "1")])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "off"
            )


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


if __name__ == "__main__":
    unittest.main()
