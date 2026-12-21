#!/usr/bin/env python3
"""Unit and integration tests for deck_server.py guard_toggle with battery_guard.py."""

from __future__ import annotations

import gc
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DECK_DIR = REPO_ROOT / "deck"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(DECK_DIR) not in sys.path:
    sys.path.insert(0, str(DECK_DIR))

import deck_server  # noqa: E402


def _write_node(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)


def _build_synthetic_sysfs(root: Path, capacity: str = "85") -> Path:
    bat = root / "class" / "power_supply" / "battery"
    _write_node(bat / "capacity", f"{capacity}\n", 0o444)
    _write_node(bat / "voltage_now", "4000000\n", 0o444)
    _write_node(bat / "current_now", "-400000\n", 0o444)
    _write_node(bat / "temp", "310\n", 0o444)
    _write_node(bat / "status", "Charging\n", 0o444)
    _write_node(bat / "charge_full", "7000000\n", 0o444)
    _write_node(bat / "charging_enabled", "1\n", 0o644)
    (root / "devices").mkdir(parents=True, exist_ok=True)
    (root / "block").mkdir(parents=True, exist_ok=True)
    return root


class TestGuardToggle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="guard_toggle_test_")
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.sys_root = _build_synthetic_sysfs(Path(self.tmpdir) / "sys", capacity="85")
        self.proc_root = Path(self.tmpdir) / "proc"
        self.proc_root.mkdir(parents=True, exist_ok=True)
        (self.proc_root / "mounts").write_text(
            f"proc /proc proc rw,relatime 0 0\nsysfs {self.sys_root} sysfs rw,relatime 0 0\n",
            encoding="utf-8",
        )
        self.token = "test-guard-toggle-token-0123456789"

        self._orig_sent = deck_server.SENT
        self._orig_b = deck_server.B
        self._orig_auth = deck_server.AUTH_TOKEN
        self._orig_extra = deck_server.GUARD_EXTRA_ARGS
        self._orig_evt = deck_server.evt

        self.events = []
        deck_server.SENT = self.sent_dir
        deck_server.B = str(self.sys_root / "class" / "power_supply" / "battery")
        deck_server.AUTH_TOKEN = self.token
        deck_server.GUARD_EXTRA_ARGS = ()
        deck_server.evt = lambda kind, msg: self.events.append((kind, msg))

        self._spawned_pids = []
        self._extra_procs = []

    def tearDown(self) -> None:
        for proc in self._extra_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
            except OSError:
                pass
        if deck_server._GUARD_PROC is not None:
            proc = deck_server._GUARD_PROC
            if isinstance(proc, subprocess.Popen) and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5.0)
                except OSError:
                    pass
        for proc in list(deck_server._RETIRED_GUARD_PROCS):
            if isinstance(proc, subprocess.Popen) and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5.0)
                except OSError:
                    pass
        deck_server._GUARD_PROC = None
        deck_server._GUARD_PROC_STARTED_AT = 0.0
        deck_server._RETIRED_GUARD_PROCS.clear()
        for pid in self._spawned_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
        deck_server.SENT = self._orig_sent
        deck_server.B = self._orig_b
        deck_server.AUTH_TOKEN = self._orig_auth
        deck_server.GUARD_EXTRA_ARGS = self._orig_extra
        deck_server.evt = self._orig_evt
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _child_zombies(self) -> list[int]:
        my_pid = os.getpid()
        zombies = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return zombies
        for name in entries:
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", "r", encoding="utf-8", errors="replace") as fh:
                    stat_txt = fh.read()
                rparen = stat_txt.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_txt[rparen + 1:].split()
                if len(fields) >= 2 and fields[0] == "Z" and int(fields[1]) == my_pid:
                    zombies.append(int(name))
            except (OSError, ValueError):
                continue
        return zombies

    def test_end_to_end_guard_toggle_on_duplicate_and_off(self) -> None:
        deck_server.GUARD_EXTRA_ARGS = (
            "--interval",
            "0.1",
            "--sys-root",
            str(self.sys_root),
            "--proc-root",
            str(self.proc_root),
            "--lock-path",
            os.path.join(self.tmpdir, "guard.lock"),
            "--log-path",
            os.path.join(self.tmpdir, "guard.jsonl"),
        )
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        # 1. Start guard via guard_toggle ON (non-blocking)
        t0 = time.monotonic()
        res_on = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(res_on["ok"])
        self.assertLess(elapsed, 2.0)
        pid = res_on["pid"]
        self._spawned_pids.append(pid)
        self.assertTrue(pid_file.read_text(encoding="utf-8").strip().isdigit())
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), pid)

        # Wait for battery_guard.py to apply hysteresis (85% -> paused, charging_enabled=0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if state_file.is_file() and ctrl_file.read_text(encoding="utf-8").strip() == "0":
                break
            time.sleep(0.05)

        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
        parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0], "paused")
        self.assertEqual(parts[1], "85")
        self.assertTrue(parts[2].isdigit())

        # 2. Duplicate guard_toggle ON must not spawn a second process
        res_dup = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_dup["ok"])
        self.assertTrue(res_dup.get("already_running"))
        self.assertEqual(res_dup["pid"], pid)
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), pid)

        # 3. Stop guard via guard_toggle OFF -> SIGTERM restores PMIC, clears pid, writes off state
        res_off = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertTrue(res_off["ok"])
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not deck_server._is_guard_pid_alive(pid) and ctrl_file.read_text(encoding="utf-8").strip() == "1":
                break
            time.sleep(0.05)

        self.assertFalse(deck_server._is_guard_pid_alive(pid))
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
        off_parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(len(off_parts), 3)
        self.assertEqual(off_parts[0], "off")
        self.assertEqual(off_parts[1], "85")
        self.assertTrue(off_parts[2].isdigit())

    def test_guard_toggle_on_sets_opt_in_env_and_detached_flags(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 424242
        fake_proc.poll.return_value = None

        with mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc) as popen_mock:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["pid"], 424242)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args.args[0]
        kwargs = popen_mock.call_args.kwargs
        self.assertEqual(cmd[1], deck_server.GUARD_SCRIPT)
        self.assertIn("--guard-state-path", cmd)
        self.assertEqual(cmd[cmd.index("--guard-state-path") + 1], f"{self.sent_dir}/guard.state")
        self.assertIn("--pid-file", cmd)
        self.assertEqual(cmd[cmd.index("--pid-file") + 1], f"{self.sent_dir}/guard-daemon.pid")
        self.assertEqual(kwargs["env"]["DECK_LAB_POWER_PROFILE"], "1")
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertNotEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertNotEqual(kwargs["stderr"], subprocess.PIPE)
        self.assertEqual(
            (Path(self.sent_dir) / "guard-daemon.pid").read_text(encoding="utf-8").strip(),
            "424242",
        )

    def test_guard_toggle_off_invalid_and_stopped_pid_fallback_atomic_state(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"

        # Spawn and immediately finish a short-lived child to obtain a guaranteed dead PID
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=5.0)
        dead_pid = str(dead_proc.pid)

        cases = [
            ("missing_pid_file", None),
            ("empty_pid_file", ""),
            ("non_numeric_pid", "not-a-pid"),
            ("negative_pid", "-42"),
            ("zero_pid", "0"),
            ("injection_pid", "123; rm -rf /"),
            ("already_stopped_pid", dead_pid),
        ]

        for label, raw_pid in cases:
            with self.subTest(case=label):
                if state_file.exists():
                    state_file.unlink()
                if raw_pid is None:
                    if pid_file.exists():
                        pid_file.unlink()
                else:
                    pid_file.write_text(raw_pid, encoding="utf-8")

                with mock.patch.object(deck_server.subprocess, "Popen") as popen_mock:
                    res = deck_server.do_action(
                        {"action": "guard_toggle", "value": "off"}, auth_token=self.token
                    )

                self.assertTrue(res["ok"])
                popen_mock.assert_not_called()
                self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
                self.assertTrue(state_file.is_file())
                parts = state_file.read_text(encoding="utf-8").strip().split()
                self.assertEqual(len(parts), 3)
                self.assertEqual(parts[0], "off")
                self.assertEqual(parts[1], "85")
                self.assertTrue(parts[2].isdigit())
                # Verify no leftover temp files in sent_dir
                leftovers = [f for f in os.listdir(self.sent_dir) if ".tmp" in f]
                self.assertEqual(leftovers, [])

    def test_guard_toggle_on_replaces_invalid_or_stale_pid(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        pid_file.write_text("corrupt-pid\n", encoding="utf-8")

        fake_proc = mock.MagicMock()
        fake_proc.pid = 515151
        fake_proc.poll.return_value = None
        with mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc) as popen_mock:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["pid"], 515151)
        popen_mock.assert_called_once()
        self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "515151")

    def test_reused_pid_on_off_does_not_kill_unrelated_process_and_resets_state(self) -> None:
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self._extra_procs.append(unrelated)

        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        pid_file.write_text(f"{unrelated.pid}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")

        self.assertFalse(deck_server._is_guard_pid_alive(unrelated.pid))

        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertTrue(res["ok"])
        # Unrelated process must still be alive (never received SIGTERM)
        self.assertIsNone(unrelated.poll())
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(parts[0], "off")
        self.assertEqual(parts[1], "85")

    def test_reused_pid_on_on_launches_real_guard_instead_of_already_running(self) -> None:
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self._extra_procs.append(unrelated)

        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        pid_file.write_text(f"{unrelated.pid}\n", encoding="utf-8")

        deck_server.GUARD_EXTRA_ARGS = (
            "--interval",
            "0.1",
            "--sys-root",
            str(self.sys_root),
            "--proc-root",
            str(self.proc_root),
            "--lock-path",
            os.path.join(self.tmpdir, "guard.lock"),
            "--log-path",
            os.path.join(self.tmpdir, "guard.jsonl"),
        )

        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("already_running", False))
        self.assertNotEqual(res["pid"], unrelated.pid)
        self._spawned_pids.append(res["pid"])
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), res["pid"])
        self.assertIsNone(unrelated.poll())

        res_off = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertTrue(res_off["ok"])
        self.assertIsNone(unrelated.poll())

    def test_immediate_standby_sysfs_partial_mount_only_surfaced_and_reaped(self) -> None:
        bat_subpath = f"{self.sys_root}/class/power_supply/battery"
        (self.proc_root / "mounts").write_text(
            f"proc /proc proc rw,relatime 0 0\n"
            f"sysfs {bat_subpath} sysfs rw,relatime 0 0\n",
            encoding="utf-8",
        )
        deck_server.GUARD_EXTRA_ARGS = (
            "--interval",
            "0.1",
            "--sys-root",
            str(self.sys_root),
            "--proc-root",
            str(self.proc_root),
            "--lock-path",
            os.path.join(self.tmpdir, "guard.lock"),
            "--log-path",
            os.path.join(self.tmpdir, "guard.jsonl"),
        )
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )
            gc.collect()

        self.assertFalse(res["ok"])
        self.assertEqual(res.get("status"), "STANDBY")
        self.assertEqual(res.get("reason"), "STANDBY_SYSFS_UNAVAILABLE")
        self.assertEqual(res.get("sysfs_reason"), "sysfs_partial_mount_only")
        self.assertEqual(res.get("exit_code"), 0)
        self.assertIn("STANDBY_SYSFS_UNAVAILABLE", res.get("err", ""))
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertTrue(state_file.is_file())
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        self.assertEqual(self._child_zombies(), [])
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_battery_guard_pid_file_cleanup_and_lock_contention_preservation(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        log_path = os.path.join(self.tmpdir, "guard.jsonl")
        state_file = Path(self.sent_dir) / "guard.state"
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"

        # 1. Start a live guard via guard_toggle ON
        deck_server.GUARD_EXTRA_ARGS = (
            "--interval",
            "0.1",
            "--sys-root",
            str(self.sys_root),
            "--proc-root",
            str(self.proc_root),
            "--lock-path",
            lock_path,
            "--log-path",
            log_path,
        )
        res_on = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_on["ok"])
        live_pid = res_on["pid"]
        self._spawned_pids.append(live_pid)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if state_file.is_file() and state_file.read_text(encoding="utf-8").startswith("paused "):
                break
            time.sleep(0.05)
        self.assertTrue(state_file.read_text(encoding="utf-8").startswith("paused "))
        state_before = state_file.read_text(encoding="utf-8")

        # 2. A second battery_guard.py with --pid-file hits STANDBY_LOCK_CONTENTION:
        #    must exit 0 and leave guard.state and guard-daemon.pid untouched.
        env = os.environ.copy()
        env["DECK_LAB_POWER_PROFILE"] = "1"
        contender = subprocess.run(
            [
                sys.executable,
                deck_server.GUARD_SCRIPT,
                "--once",
                "--sys-root",
                str(self.sys_root),
                "--proc-root",
                str(self.proc_root),
                "--lock-path",
                lock_path,
                "--log-path",
                log_path,
                "--guard-state-path",
                str(state_file),
                "--pid-file",
                str(pid_file),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(contender.returncode, 0)
        payload = json.loads(contender.stdout)
        self.assertEqual(payload["status"], "STANDBY")
        self.assertEqual(payload["reason"], "STANDBY_LOCK_CONTENTION")
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), live_pid)
        self.assertEqual(state_file.read_text(encoding="utf-8"), state_before)

        # 3. Stop live guard via SIGTERM directly -> battery_guard.py clears its own pid_file on exit
        os.kill(live_pid, signal.SIGTERM)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not deck_server._is_guard_pid_alive(live_pid) and pid_file.read_text(encoding="utf-8") == "":
                break
            time.sleep(0.05)
        self.assertFalse(deck_server._is_guard_pid_alive(live_pid))
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")

    def test_full_lifecycle_emits_no_resource_warnings_or_zombies(self) -> None:
        deck_server.GUARD_EXTRA_ARGS = (
            "--interval",
            "0.1",
            "--sys-root",
            str(self.sys_root),
            "--proc-root",
            str(self.proc_root),
            "--lock-path",
            os.path.join(self.tmpdir, "guard.lock"),
            "--log-path",
            os.path.join(self.tmpdir, "guard.jsonl"),
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            res_on = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )
            self.assertTrue(res_on["ok"])
            self._spawned_pids.append(res_on["pid"])

            res_dup = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )
            self.assertTrue(res_dup["ok"])
            self.assertTrue(res_dup.get("already_running"))

            res_off = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
            self.assertTrue(res_off["ok"])
            gc.collect()

        self.assertEqual(self._child_zombies(), [])
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_is_guard_pid_alive_enforces_lock_holder_and_grace_window(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        Path(lock_path).write_text("999999\n", encoding="utf-8")
        deck_server.GUARD_EXTRA_ARGS = ("--lock-path", lock_path)

        my_pid = os.getpid()
        with mock.patch.object(deck_server, "_is_guard_cmdline", return_value=True):
            # Unlocked lockfile outside grace window -> rejected
            self.assertFalse(deck_server._is_guard_pid_alive(my_pid))

            # Unlocked lockfile within grace window -> allowed
            fake_proc = mock.Mock(pid=my_pid)
            fake_proc.poll.return_value = None
            deck_server._GUARD_PROC = fake_proc
            deck_server._GUARD_PROC_STARTED_AT = time.monotonic()
            self.assertTrue(deck_server._is_guard_pid_alive(my_pid))

            # Held lockfile with mismatched owner PID -> rejected even within grace window
            with mock.patch.object(
                deck_server, "_probe_guard_lock", return_value=("held", my_pid + 1)
            ):
                self.assertFalse(deck_server._is_guard_pid_alive(my_pid))

            # Held lockfile with matching owner PID -> accepted
            with mock.patch.object(
                deck_server, "_probe_guard_lock", return_value=("held", my_pid)
            ):
                self.assertTrue(deck_server._is_guard_pid_alive(my_pid))


if __name__ == "__main__":
    unittest.main()
