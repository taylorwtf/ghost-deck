#!/usr/bin/env python3
"""Unit tests for atomic charge-current baseline persistence in BatteryGuard."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Tuple
from unittest import mock

from deck.lab.power_profile import (
    DEFAULT_BATTERY_GUARD_BASELINE_NAME,
    DEFAULT_BATTERY_GUARD_BASELINE_PATH,
    DEFAULT_OUT_DIR,
    ENV_OPT_IN,
    STANDBY_NO_WRITABLE_PMIC,
    STANDBY_WRITE_ERROR,
    STATUS_OK,
    STATUS_STANDBY,
)
from deck.lab.power_profile.battery_guard import (
    BatteryGuard,
    _build_parser,
    clear_charge_current_baseline,
    load_charge_current_baseline,
    resolve_battery_guard_baseline_path,
    restore_paused_pmic_charging,
    save_charge_current_baseline,
    select_writable_pmic_control,
)


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_current_limit_sysfs(
    root: Path,
    *,
    current_max: str = "2000000",
    current_mode: int = 0o644,
    capacity: str = "82",
) -> Tuple[Path, Path, Path]:
    (root / "devices").mkdir(parents=True, exist_ok=True)
    (root / "class" / "power_supply" / "battery").mkdir(parents=True, exist_ok=True)
    (root / "block").mkdir(parents=True, exist_ok=True)

    bat_dir = root / "class" / "power_supply" / "battery"
    cap_file = bat_dir / "capacity"
    ctrl_file = bat_dir / "constant_charge_current_max"
    _write_node(cap_file, f"{capacity}\n", 0o444)
    _write_node(bat_dir / "voltage_now", "4000000\n", 0o444)
    _write_node(bat_dir / "current_now", "-500000\n", 0o444)
    _write_node(bat_dir / "status", "Charging\n", 0o444)
    _write_node(ctrl_file, f"{current_max}\n", current_mode)
    return root, ctrl_file, cap_file


class TestBatteryGuardBaselinePersistence(unittest.TestCase):
    def test_default_baseline_constants(self) -> None:
        self.assertEqual(
            DEFAULT_BATTERY_GUARD_BASELINE_NAME, "battery_guard_baseline.json"
        )
        self.assertEqual(
            DEFAULT_BATTERY_GUARD_BASELINE_PATH,
            os.path.join(DEFAULT_OUT_DIR, DEFAULT_BATTERY_GUARD_BASELINE_NAME),
        )

    def test_resolve_baseline_path_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            explicit = os.path.join(tmp, "custom.json")
            out_dir = os.path.join(tmp, "out")
            lock_path = os.path.join(tmp, "locks", "guard.lock")
            env = {"DECK_LAB_RUNTIME_ROOT": os.path.join(tmp, "rt")}

            self.assertEqual(
                resolve_battery_guard_baseline_path(
                    baseline_path=explicit,
                    out_dir=out_dir,
                    lock_path=lock_path,
                    env=env,
                ),
                explicit,
            )
            self.assertEqual(
                resolve_battery_guard_baseline_path(
                    out_dir=out_dir,
                    lock_path=lock_path,
                    env=env,
                ),
                os.path.join(out_dir, DEFAULT_BATTERY_GUARD_BASELINE_NAME),
            )
            self.assertEqual(
                resolve_battery_guard_baseline_path(
                    lock_path=lock_path,
                    env=env,
                ),
                os.path.join(
                    os.path.dirname(os.path.abspath(lock_path)),
                    DEFAULT_BATTERY_GUARD_BASELINE_NAME,
                ),
            )
            self.assertEqual(
                resolve_battery_guard_baseline_path(env=env),
                os.path.join(
                    tmp,
                    "rt",
                    "power_profile",
                    DEFAULT_BATTERY_GUARD_BASELINE_NAME,
                ),
            )

    def test_cli_parser_accepts_baseline_path(self) -> None:
        args = _build_parser().parse_args(["--baseline-path", "/tmp/custom_base.json"])
        self.assertEqual(args.baseline_path, "/tmp/custom_base.json")

    def test_once_pause_followed_by_once_resume_without_manual_sysfs_rewrite(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root, ctrl_file, cap_file = _build_current_limit_sysfs(
                Path(tmp) / "sys",
                current_max="2000000",
                capacity="85",
            )
            state_path = os.path.join(tmp, "guard.state")
            lock_path = os.path.join(tmp, "guard.lock")
            log_path = os.path.join(tmp, "guard.jsonl")
            expected_baseline_path = os.path.join(
                tmp, DEFAULT_BATTERY_GUARD_BASELINE_NAME
            )

            # First --once at 85%: persists baseline and writes "0"
            guard1 = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            self.assertEqual(guard1.baseline_path, expected_baseline_path)
            res_pause = guard1.run(once=True)
            self.assertEqual(res_pause["status"], STATUS_OK)
            self.assertEqual(res_pause["final_mode"], "paused")
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
            self.assertTrue(os.path.isfile(expected_baseline_path))

            snap = json.loads(Path(expected_baseline_path).read_text(encoding="utf-8"))
            self.assertEqual(snap["version"], 1)
            self.assertEqual(snap["key"], "battery/constant_charge_current_max")
            self.assertEqual(
                snap["path"], os.path.normpath(os.path.abspath(str(ctrl_file)))
            )
            self.assertEqual(snap["baseline_value"], 2000000)
            self.assertIn("utc", snap)

            # Restart --once while still paused (85%) must NOT overwrite baseline with 0
            guard_still_high = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_still_high = guard_still_high.run(once=True)
            self.assertEqual(res_still_high["status"], STATUS_OK)
            self.assertEqual(res_still_high["final_mode"], "paused")
            snap_after = json.loads(
                Path(expected_baseline_path).read_text(encoding="utf-8")
            )
            self.assertEqual(snap_after["baseline_value"], 2000000)

            # Drop capacity to 35% WITHOUT manually rewriting ctrl_file -> resumes to 2000000
            os.chmod(cap_file, 0o644)
            cap_file.write_text("35\n", encoding="utf-8")
            os.chmod(cap_file, 0o444)

            guard2 = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=lock_path,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res_resume = guard2.run(once=True)
            self.assertEqual(res_resume["status"], STATUS_OK)
            self.assertEqual(res_resume["final_mode"], "charging")
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "2000000")
            self.assertFalse(os.path.exists(expected_baseline_path))

    def test_continuous_mode_crash_recovery_restores_baseline_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root, ctrl_file, _ = _build_current_limit_sysfs(
                Path(tmp) / "sys",
                current_max="1500000",
                capacity="86",
            )
            out_dir = os.path.join(tmp, "out")
            state_path = os.path.join(tmp, "guard.state")
            baseline_path = os.path.join(out_dir, DEFAULT_BATTERY_GUARD_BASELINE_NAME)

            # Simulate pause followed by crash (once=True leaves PMIC paused & snapshot on disk)
            guard_crashed = BatteryGuard(
                sys_root=str(sys_root),
                out_dir=out_dir,
                guard_state_path=state_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res1 = guard_crashed.run(once=True)
            self.assertEqual(res1["status"], STATUS_OK)
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
            self.assertTrue(os.path.isfile(baseline_path))

            # Restart in continuous mode: recovers saved baseline and restores on clean exit
            guard_recovered = BatteryGuard(
                interval_seconds=0.05,
                sys_root=str(sys_root),
                out_dir=out_dir,
                guard_state_path=state_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res2 = guard_recovered.run(max_cycles=1)
            self.assertEqual(res2["status"], STATUS_OK)
            self.assertEqual(
                res2["restored_pmic"],
                {
                    "ok": True,
                    "error": None,
                    "path": str(ctrl_file),
                    "value": "1500000",
                },
            )
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1500000")
            self.assertFalse(os.path.exists(baseline_path))

    def test_restore_paused_pmic_charging_with_and_without_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root, ctrl_file, _ = _build_current_limit_sysfs(
                Path(tmp) / "sys",
                current_max="0",
                capacity="85",
            )
            out_dir = os.path.join(tmp, "out")
            lock_path = os.path.join(out_dir, "battery_guard.lock")
            baseline_path = os.path.join(out_dir, DEFAULT_BATTERY_GUARD_BASELINE_NAME)

            # Without snapshot: refuses to invent a charge current limit
            res_missing = restore_paused_pmic_charging(
                sys_root=str(sys_root),
                out_dir=out_dir,
                lock_path=lock_path,
            )
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["status"], STATUS_STANDBY)
            self.assertEqual(res_missing["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("refusing to invent a charge current limit", res_missing["error"])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")

            # With valid snapshot: failed sysfs write keeps snapshot intact
            save_charge_current_baseline(
                baseline_path,
                key="battery/constant_charge_current_max",
                path=str(ctrl_file),
                baseline_value="2200000",
            )
            res_write_fail = restore_paused_pmic_charging(
                sys_root=str(sys_root),
                out_dir=out_dir,
                lock_path=lock_path,
                write_fn=lambda _p, _v: (False, "PermissionError: denied"),
            )
            self.assertFalse(res_write_fail["ok"])
            self.assertEqual(res_write_fail["reason"], STANDBY_WRITE_ERROR)
            self.assertTrue(os.path.isfile(baseline_path))

            # Subsequent restore with writable sysfs restores saved baseline and clears snapshot
            res_ok = restore_paused_pmic_charging(
                sys_root=str(sys_root),
                out_dir=out_dir,
                lock_path=lock_path,
            )
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["status"], STATUS_OK)
            self.assertEqual(res_ok["reason"], "restored")
            self.assertEqual(
                res_ok["restored"],
                [
                    {
                        "key": "battery/constant_charge_current_max",
                        "path": str(ctrl_file),
                        "from_value": "0",
                        "value": "2200000",
                    }
                ],
            )
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "2200000")
            self.assertFalse(os.path.exists(baseline_path))

    def test_snapshot_write_failure_aborts_before_sysfs_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root, ctrl_file, _ = _build_current_limit_sysfs(
                Path(tmp) / "sys",
                current_max="2000000",
                capacity="90",
            )
            state_path = os.path.join(tmp, "guard.state")
            lock_path = os.path.join(tmp, "guard.lock")
            log_path = os.path.join(tmp, "guard.jsonl")
            ready_path = os.path.join(tmp, "ready.json")
            baseline_path = os.path.join(tmp, "baseline.json")
            writes = []

            def recording_write(path: str, value: str):
                writes.append((path, value))
                return True, None

            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=lock_path,
                baseline_path=baseline_path,
                guard_state_path=state_path,
                log_path=log_path,
                ready_file=ready_path,
                env={ENV_OPT_IN: "1"},
                write_fn=recording_write,
                install_signals=False,
            )
            with mock.patch(
                "deck.lab.power_profile.battery_guard.atomic_write_json",
                side_effect=PermissionError("read-only fs"),
            ):
                res = guard.run(once=True)

            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("PermissionError", res["error"])
            self.assertEqual(writes, [])
            self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "2000000")
            self.assertEqual(
                Path(state_path).read_text(encoding="utf-8").split()[0], "standby"
            )

    def test_rejects_corrupt_symlink_nonregular_nonpositive_and_mismatched_snapshots(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root, ctrl_file, _ = _build_current_limit_sysfs(
                Path(tmp) / "sys",
                current_max="0",
                capacity="35",
            )
            expected_path = str(ctrl_file)
            lock_path = os.path.join(tmp, "guard.lock")
            state_path = os.path.join(tmp, "guard.state")
            log_path = os.path.join(tmp, "guard.jsonl")

            # 1. Corrupt JSON
            corrupt_path = os.path.join(tmp, "corrupt.json")
            Path(corrupt_path).write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(
                load_charge_current_baseline(corrupt_path, expected_path=expected_path)
            )

            # 2. Symlinked snapshot
            real_snap = os.path.join(tmp, "real.json")
            save_charge_current_baseline(
                real_snap,
                key="battery/constant_charge_current_max",
                path=expected_path,
                baseline_value=2000000,
            )
            link_snap = os.path.join(tmp, "link.json")
            os.symlink(real_snap, link_snap)
            self.assertIsNone(
                load_charge_current_baseline(link_snap, expected_path=expected_path)
            )
            self.assertFalse(clear_charge_current_baseline(link_snap))
            self.assertTrue(os.path.islink(link_snap))

            # 3. Non-regular file (directory)
            dir_snap = os.path.join(tmp, "dir_snap")
            os.mkdir(dir_snap)
            self.assertIsNone(
                load_charge_current_baseline(dir_snap, expected_path=expected_path)
            )

            # 4. Mismatched sysfs path
            mismatch_snap = os.path.join(tmp, "mismatch.json")
            save_charge_current_baseline(
                mismatch_snap,
                key="battery/constant_charge_current_max",
                path="/sys/class/power_supply/other/constant_charge_current_max",
                baseline_value=2000000,
            )
            self.assertIsNone(
                load_charge_current_baseline(mismatch_snap, expected_path=expected_path)
            )

            # 5. Non-positive or bool baseline values
            for bad_val in (0, -500000, "0", "-1", True, False, None, "abc", 1.5):
                bad_snap = os.path.join(tmp, "bad_val.json")
                Path(bad_snap).write_text(
                    json.dumps(
                        {
                            "version": 1,
                            "key": "battery/constant_charge_current_max",
                            "path": os.path.normpath(os.path.abspath(expected_path)),
                            "baseline_value": bad_val,
                            "utc": "2027-01-01T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertIsNone(
                    load_charge_current_baseline(bad_snap, expected_path=expected_path),
                    msg=f"Expected rejection for baseline_value={bad_val!r}",
                )

            # Guard with mismatched snapshot enters STANDBY_NO_WRITABLE_PMIC
            guard = BatteryGuard(
                sys_root=str(sys_root),
                lock_path=lock_path,
                baseline_path=mismatch_snap,
                guard_state_path=state_path,
                log_path=log_path,
                env={ENV_OPT_IN: "1"},
                install_signals=False,
            )
            res = guard.run(once=True)
            self.assertEqual(res["status"], STATUS_STANDBY)
            self.assertEqual(res["reason"], STANDBY_NO_WRITABLE_PMIC)

            # restore_paused_pmic_charging with symlink snapshot refuses to invent a limit
            res_restore = restore_paused_pmic_charging(
                sys_root=str(sys_root),
                lock_path=lock_path,
                baseline_path=link_snap,
            )
            self.assertFalse(res_restore["ok"])
            self.assertEqual(res_restore["reason"], STANDBY_WRITE_ERROR)
            self.assertIn("refusing to invent", res_restore["error"])

    def test_select_writable_pmic_control_with_saved_baseline(self) -> None:
        manifest = {
            "power_supply": {
                "pmic_controls": {
                    "battery/constant_charge_current_max": {
                        "path": "/sys/class/power_supply/battery/constant_charge_current_max",
                        "write_eligible": True,
                        "value": "0",
                    }
                }
            }
        }
        self.assertIsNone(select_writable_pmic_control(manifest))
        self.assertIsNone(
            select_writable_pmic_control(manifest, saved_charge_current_baseline="0")
        )
        self.assertIsNone(
            select_writable_pmic_control(manifest, saved_charge_current_baseline="-10")
        )
        selected = select_writable_pmic_control(
            manifest, saved_charge_current_baseline="1800000"
        )
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected["charge_value"], "1800000")
        self.assertEqual(selected["baseline_value"], "1800000")
        self.assertEqual(selected["pause_value"], "0")


if __name__ == "__main__":
    unittest.main()
