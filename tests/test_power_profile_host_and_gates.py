#!/usr/bin/env python3
"""Unit and end-to-end tests for host-side power daemon, shared state contract, and gates.py."""

from __future__ import annotations

import json
import os
import shutil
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

from deck.lab.power_profile import gates as power_gates
from deck.lab.power_profile import state_contract
from deck.lab.runtime import JSON_LOAD_MISSING, JSON_LOAD_OK

HOST_DAEMON_SCRIPT = REPO_ROOT / "boot" / "98-power-daemon.sh"
GATES_SCRIPT = REPO_ROOT / "deck" / "lab" / "power_profile" / "gates.py"


def _write_file(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_mock_host_sysfs(root: Path, *, capacity: int = 85) -> tuple[Path, Path]:
    """Create a realistic mock Android host /sys + /proc/mounts tree."""
    sys_root = root / "sys"
    proc_root = root / "proc"
    proc_root.mkdir(parents=True, exist_ok=True)
    (proc_root / "mounts").write_text(
        f"sysfs {sys_root} sysfs rw,seclabel,relatime 0 0\n",
        encoding="utf-8",
    )

    # cpufreq
    cpu0 = sys_root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
    _write_file(cpu0 / "scaling_governor", "interactive\n", 0o644)
    _write_file(cpu0 / "scaling_available_governors", "interactive powersave performance\n", 0o444)
    _write_file(cpu0 / "scaling_min_freq", "652800\n", 0o644)
    _write_file(cpu0 / "scaling_max_freq", "2016000\n", 0o644)
    _write_file(cpu0 / "scaling_available_frequencies", "652800 1036800 1401600 2016000\n", 0o444)

    # devfreq
    df0 = sys_root / "class" / "devfreq" / "1c00000.qcom,kgsl-3d0"
    _write_file(df0 / "governor", "msm-adreno-tz\n", 0o644)
    _write_file(df0 / "available_governors", "msm-adreno-tz powersave performance\n", 0o444)
    _write_file(df0 / "min_freq", "133000000\n", 0o644)
    _write_file(df0 / "max_freq", "650000000\n", 0o644)
    _write_file(df0 / "available_frequencies", "133000000 320000000 650000000\n", 0o444)

    # battery + usb power_supply
    bat = sys_root / "class" / "power_supply" / "battery"
    _write_file(bat / "capacity", f"{capacity}\n", 0o444)
    _write_file(bat / "voltage_now", "4100000\n", 0o444)
    _write_file(bat / "current_now", "-350000\n", 0o444)
    _write_file(bat / "temp", "310\n", 0o444)
    _write_file(bat / "status", "Charging\n", 0o444)
    _write_file(bat / "charge_full", "7000000\n", 0o444)
    _write_file(bat / "charging_enabled", "1\n", 0o644)

    usb = sys_root / "class" / "power_supply" / "usb"
    _write_file(usb / "online", "1\n", 0o444)
    _write_file(usb / "present", "1\n", 0o444)
    _write_file(usb / "type", "USB_DCP\n", 0o444)

    # thermal & zram
    tz0 = sys_root / "class" / "thermal" / "thermal_zone0"
    _write_file(tz0 / "type", "tsens_tz_sensor0\n", 0o444)
    _write_file(tz0 / "temp", "345\n", 0o444)
    _write_file(sys_root / "block" / "zram0" / "mm_stat", "104857600 31457280 0 33554432 41943040\n", 0o444)

    return sys_root, proc_root


class TestSharedStateContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="power_contract_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parse_and_read_guard_state_validation_and_symlink_refusal(self) -> None:
        parsed, err = state_contract.parse_guard_state_text("paused 82 1735689600\n")
        self.assertIsNone(err)
        self.assertEqual(parsed, {"token": "paused", "capacity_pct": 82, "unix_ts": 1735689600})

        for bad in ("", "charging 50", "unknown 50 100", "charging 101 100", "charging -1 100", "charging 50 0"):
            p, e = state_contract.parse_guard_state_text(bad)
            self.assertIsNone(p)
            self.assertIsNotNone(e)

        # Missing file
        st, data, _ = state_contract.read_guard_state(self.tmpdir)
        self.assertEqual(st, JSON_LOAD_MISSING)
        self.assertIsNone(data)

        # Symlink refusal
        real_f = self.tmpdir / "real.state"
        real_f.write_text("charging 60 1735689600\n", encoding="utf-8")
        os.symlink(real_f, self.tmpdir / "guard.state")
        st_sym, data_sym, err_sym = state_contract.read_guard_state(self.tmpdir)
        self.assertEqual(st_sym, "ERROR")
        self.assertIsNone(data_sym)
        self.assertTrue(err_sym)

    def test_write_and_read_shared_power_state_roundtrip(self) -> None:
        state_contract.write_profile_status(
            self.tmpdir,
            status="OK",
            active_profile="recon_low_heat",
            baseline_restored=False,
            reason="profile_applied",
        )
        state_contract.write_guard_status(
            self.tmpdir,
            status="OK",
            mode="paused",
            capacity_pct=84,
            pmic_control="battery/charging_enabled",
            reason="active",
            guard_state_path=self.tmpdir / "guard.state",
        )
        (self.tmpdir / "guard.state").write_text("paused 84 1735689600\n", encoding="utf-8")

        combined = state_contract.read_shared_power_state(self.tmpdir)
        self.assertEqual(combined["profile_status"]["status"], JSON_LOAD_OK)
        self.assertEqual(combined["profile_status"]["data"]["active_profile"], "recon_low_heat")
        self.assertEqual(combined["guard_status"]["status"], JSON_LOAD_OK)
        self.assertEqual(combined["guard_status"]["data"]["mode"], "paused")
        self.assertEqual(combined["guard_state"]["status"], JSON_LOAD_OK)
        self.assertEqual(combined["guard_state"]["data"]["capacity_pct"], 84)


class TestPowerProfileGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="power_gates_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_valid_artifacts(self, *, include_soak: bool = False) -> None:
        manifest = {
            "stage": "stage1_probe",
            "status": "OK",
            "reason": "probe_complete",
            "sysfs": {
                "sys_root": "/sys",
                "available": True,
                "exists": True,
                "populated": True,
                "reason": "ok",
            },
            "devfreq": {
                "present": True,
                "device_count": 1,
                "verification_status": "verified",
                "writable_controls": [
                    {"device": "kgsl-3d0", "attribute": "governor", "path": "/sys/class/devfreq/kgsl-3d0/governor"}
                ],
                "devices": {
                    "kgsl-3d0": {
                        "attributes": {
                            "governor": {
                                "exists": True,
                                "write_eligible": True,
                                "verification_status": "verified_writable",
                            }
                        }
                    }
                },
            },
            "power_supply": {
                "battery_present": True,
                "pmic_controls": {
                    "battery/charging_enabled": {
                        "exists": True,
                        "write_eligible": True,
                        "verification_status": "verified_writable",
                    }
                },
                "writable_pmic_controls": [
                    {
                        "key": "battery/charging_enabled",
                        "supply": "battery",
                        "attribute": "charging_enabled",
                        "path": "/sys/class/power_supply/battery/charging_enabled",
                    }
                ],
            },
        }
        (self.tmpdir / "capability_manifest.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )
        (self.tmpdir / "guard.state").write_text("paused 82 1735689600\n", encoding="utf-8")
        state_contract.write_guard_status(
            self.tmpdir,
            status="OK",
            mode="paused",
            capacity_pct=82,
            pmic_control="battery/charging_enabled",
            reason="active",
            guard_state_path=self.tmpdir / "guard.state",
        )
        state_contract.write_profile_status(
            self.tmpdir,
            status="OK",
            active_profile=None,
            baseline_restored=True,
            reason="host_probe_complete",
        )
        if include_soak:
            soak = {
                "status": "PASS",
                "elapsed_sec": 1260.0,
                "peak_total_rss_mb": 210.5,
                "new_oom_events": [],
                "production_restarts": 0,
            }
            (self.tmpdir / "latest_soak.json").write_text(
                json.dumps(soak, indent=2), encoding="utf-8"
            )

    def test_empty_dir_reports_pending_and_blocked(self) -> None:
        report = power_gates.evaluate_all_gates(self.tmpdir)
        self.assertFalse(report["graduation_ready"])
        self.assertEqual(report["gates"][0]["status"], "PENDING")
        self.assertEqual(report["gates"][1]["status"], "PENDING")
        self.assertEqual(report["gates"][2]["status"], "PENDING")
        self.assertEqual(report["gates"][3]["status"], "BLOCKED")

    def test_all_gates_pass_without_chroot_sysfs(self) -> None:
        self._write_valid_artifacts(include_soak=True)
        report = power_gates.evaluate_all_gates(self.tmpdir)
        self.assertTrue(report["graduation_ready"])
        self.assertEqual([g["status"] for g in report["gates"]], ["PASS", "PASS", "PASS", "READY"])

        # Direct CLI execution without PYTHONPATH
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, str(GATES_SCRIPT), "--out-dir", str(self.tmpdir), "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["graduation_ready"])

    def test_gate1_fails_when_any_hardware_assumption_missing(self) -> None:
        self._write_valid_artifacts(include_soak=False)
        manifest_path = self.tmpdir / "capability_manifest.json"
        base = json.loads(manifest_path.read_text(encoding="utf-8"))

        # Missing writable PMIC
        bad_pmic = json.loads(json.dumps(base))
        bad_pmic["power_supply"]["writable_pmic_controls"] = []
        manifest_path.write_text(json.dumps(bad_pmic), encoding="utf-8")
        g1 = power_gates.evaluate_gate_1(self.tmpdir)
        self.assertEqual(g1["status"], "FAIL")
        self.assertFalse(g1["assumptions"]["pmic_controls"]["passed"])

        # Missing devfreq
        bad_df = json.loads(json.dumps(base))
        bad_df["devfreq"]["writable_controls"] = []
        manifest_path.write_text(json.dumps(bad_df), encoding="utf-8")
        g1 = power_gates.evaluate_gate_1(self.tmpdir)
        self.assertEqual(g1["status"], "FAIL")
        self.assertFalse(g1["assumptions"]["devfreq_controls"]["passed"])

        # Host sysfs unavailable
        bad_sys = json.loads(json.dumps(base))
        bad_sys["sysfs"]["available"] = False
        manifest_path.write_text(json.dumps(bad_sys), encoding="utf-8")
        g1 = power_gates.evaluate_gate_1(self.tmpdir)
        self.assertEqual(g1["status"], "FAIL")
        self.assertFalse(g1["assumptions"]["host_sysfs_visibility"]["passed"])

    def test_gate2_detects_guard_state_mode_mismatch(self) -> None:
        self._write_valid_artifacts(include_soak=False)
        (self.tmpdir / "guard.state").write_text("charging 82 1735689600\n", encoding="utf-8")
        g2 = power_gates.evaluate_gate_2(self.tmpdir)
        self.assertEqual(g2["status"], "FAIL")
        self.assertIn("!=", g2["reason"])


class TestDeckServerSharedGuardFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="deck_server_shared_guard_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_battery_reads_shared_host_guard_state_when_local_missing(self) -> None:
        from deck import deck_server

        sent_dir = self.tmpdir / "sent"
        sent_dir.mkdir()
        shared_dir = self.tmpdir / "shared_power"
        shared_dir.mkdir()
        (shared_dir / "guard.state").write_text("paused 83 1735689600\n", encoding="utf-8")

        with (
            mock.patch.object(deck_server, "SENT", str(sent_dir)),
            mock.patch.object(deck_server, "B", str(self.tmpdir / "no_bat")),
            mock.patch.object(deck_server, "DEFAULT_POWER_PROFILE_STATE_DIR", str(shared_dir)),
        ):
            res = deck_server.battery()
        self.assertEqual(res["guard"], "paused")


class TestHostPowerDaemonLauncher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="host_power_daemon_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _base_env(self, sys_root: Path, proc_root: Path, state_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "DECK_LAB_POWER_PROFILE": "1",
                "SYS_ROOT": str(sys_root),
                "PROC_ROOT": str(proc_root),
                "POWER_PROFILE_STATE_DIR": str(state_dir),
                "POWER_GUARD_STATE_PATH": str(state_dir / "guard.state"),
                "POWER_DAEMON_SKIP_BOOT_WAIT": "1",
                "POWER_DAEMON_CONF": str(self.tmpdir / "nonexistent.conf"),
                "DECK_ROOT": str(REPO_ROOT),
            }
        )
        return env

    def test_opt_in_disabled_exits_zero_with_zero_writes(self) -> None:
        sys_root, proc_root = _build_mock_host_sysfs(self.tmpdir, capacity=85)
        state_dir = self.tmpdir / "state"
        env = self._base_env(sys_root, proc_root, state_dir)
        env.pop("DECK_LAB_POWER_PROFILE", None)

        proc = subprocess.run(
            ["sh", str(HOST_DAEMON_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(state_dir.exists())
        self.assertEqual(
            (sys_root / "class/power_supply/battery/charging_enabled").read_text(encoding="utf-8").strip(),
            "1",
        )

    def test_shell_mode_host_probe_and_guard_passes_chroot_gates(self) -> None:
        sys_root, proc_root = _build_mock_host_sysfs(self.tmpdir, capacity=85)
        state_dir = self.tmpdir / "state"
        env = self._base_env(sys_root, proc_root, state_dir)
        env["POWER_DAEMON_MODE"] = "shell"
        env["POWER_DAEMON_ONCE"] = "1"

        proc = subprocess.run(
            ["sh", str(HOST_DAEMON_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            (sys_root / "class/power_supply/battery/charging_enabled").read_text(encoding="utf-8").strip(),
            "0",
        )
        self.assertTrue((state_dir / "capability_manifest.json").is_file())
        self.assertTrue((state_dir / "guard.state").is_file())
        self.assertTrue((state_dir / "guard_status.json").is_file())
        self.assertTrue((state_dir / "profile_status.json").is_file())

        # Chroot gates.py validates the host-generated shared artifacts without needing /sys
        gate_proc = subprocess.run(
            [sys.executable, str(GATES_SCRIPT), "--out-dir", str(state_dir), "--assumptions-only", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(gate_proc.returncode, 0, gate_proc.stdout + gate_proc.stderr)
        report = json.loads(gate_proc.stdout)
        self.assertTrue(report["hardware_assumptions_verified"])
        self.assertEqual(report["gates"][0]["status"], "PASS")
        self.assertEqual(report["gates"][1]["status"], "PASS")

    def test_python_host_mode_passes_chroot_gates(self) -> None:
        sys_root, proc_root = _build_mock_host_sysfs(self.tmpdir, capacity=88)
        state_dir = self.tmpdir / "state_py"
        env = self._base_env(sys_root, proc_root, state_dir)
        env["POWER_DAEMON_MODE"] = "python"
        env["HOST_PYTHON"] = sys.executable
        env["POWER_DAEMON_ONCE"] = "1"

        proc = subprocess.run(
            ["sh", str(HOST_DAEMON_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            (sys_root / "class/power_supply/battery/charging_enabled").read_text(encoding="utf-8").strip(),
            "0",
        )
        report = power_gates.evaluate_hardware_assumptions(state_dir)
        self.assertTrue(report["hardware_assumptions_verified"], report)

    def test_shell_mode_sigterm_fails_closed_and_restores_pmic_charging(self) -> None:
        sys_root, proc_root = _build_mock_host_sysfs(self.tmpdir, capacity=90)
        state_dir = self.tmpdir / "state_sig"
        env = self._base_env(sys_root, proc_root, state_dir)
        env["POWER_DAEMON_MODE"] = "shell"
        env["POWER_DAEMON_ONCE"] = "0"
        env["POWER_GUARD_INTERVAL"] = "10"

        ce_path = sys_root / "class/power_supply/battery/charging_enabled"
        with subprocess.Popen(
            ["sh", str(HOST_DAEMON_SCRIPT)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        ) as proc:
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if ce_path.read_text(encoding="utf-8").strip() == "0" and (state_dir / "guard.state").is_file():
                        break
                    time.sleep(0.05)
                self.assertEqual(ce_path.read_text(encoding="utf-8").strip(), "0")
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

        # PMIC charging must be restored to 1 on SIGTERM
        self.assertEqual(ce_path.read_text(encoding="utf-8").strip(), "1")
        self.assertTrue((state_dir / "guard.state").read_text(encoding="utf-8").startswith("off "))

    def test_shell_mode_unreadable_capacity_restores_pmic_and_enters_standby(self) -> None:
        sys_root, proc_root = _build_mock_host_sysfs(self.tmpdir, capacity=999)
        # Pre-pause PMIC with invalid out-of-range capacity
        ce_path = sys_root / "class/power_supply/battery/charging_enabled"
        ce_path.write_text("0\n", encoding="utf-8")

        state_dir = self.tmpdir / "state_bad_cap"
        env = self._base_env(sys_root, proc_root, state_dir)
        env["POWER_DAEMON_MODE"] = "shell"
        env["POWER_DAEMON_ONCE"] = "1"

        proc = subprocess.run(
            ["sh", str(HOST_DAEMON_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(ce_path.read_text(encoding="utf-8").strip(), "1")
        self.assertTrue((state_dir / "guard.state").read_text(encoding="utf-8").startswith("standby "))

    def test_symlink_state_dir_refused(self) -> None:
        sys_root, proc_root = _build_mock_host_sysfs(self.tmpdir, capacity=85)
        real_dir = self.tmpdir / "real_state"
        real_dir.mkdir()
        sym_dir = self.tmpdir / "sym_state"
        os.symlink(real_dir, sym_dir)

        env = self._base_env(sys_root, proc_root, sym_dir)
        env["POWER_DAEMON_MODE"] = "shell"
        env["POWER_DAEMON_ONCE"] = "1"
        proc = subprocess.run(
            ["sh", str(HOST_DAEMON_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((real_dir / "capability_manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
