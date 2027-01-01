#!/usr/bin/env python3
"""Unit and integration tests for deck_server.py guard_toggle with battery_guard.py."""

from __future__ import annotations

import json
import os
import shutil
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
DECK_DIR = REPO_ROOT / "deck"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(DECK_DIR) not in sys.path:
    sys.path.insert(0, str(DECK_DIR))

import deck_server  # noqa: E402
from deck.lab.power_profile.io_utils import LockBusyError, SingleInstanceLock  # noqa: E402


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

    def tearDown(self) -> None:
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

    def _make_ready_popen_side_effect(self, fake_proc, payload=None):
        def _fake_popen(cmd, **kwargs):
            if "--ready-file" in cmd:
                ready_path = cmd[cmd.index("--ready-file") + 1]
                data = payload if payload is not None else {
                    "status": "ok",
                    "reason": None,
                    "mode": "paused",
                    "pid": fake_proc.pid,
                }
                Path(ready_path).write_text(json.dumps(data), encoding="utf-8")
            return fake_proc
        return _fake_popen

    def test_guard_toggle_on_sets_opt_in_env_and_detached_flags(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 424242
        fake_proc.poll.return_value = None

        with mock.patch.object(
            deck_server.subprocess,
            "Popen",
            side_effect=self._make_ready_popen_side_effect(fake_proc),
        ) as popen_mock, mock.patch.object(
            deck_server, "_is_guard_pid_alive", return_value=True
        ):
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
        self.assertIn("--ready-file", cmd)
        ready_path = cmd[cmd.index("--ready-file") + 1]
        self.assertFalse(os.path.exists(ready_path))
        self.assertEqual(kwargs["env"]["DECK_LAB_POWER_PROFILE"], "1")
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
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
        with mock.patch.object(
            deck_server.subprocess,
            "Popen",
            side_effect=self._make_ready_popen_side_effect(fake_proc),
        ) as popen_mock, mock.patch.object(
            deck_server, "_is_guard_pid_alive", return_value=True
        ):
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["pid"], 515151)
        popen_mock.assert_called_once()
        self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "515151")

    def _configure_real_guard_args(self) -> str:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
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
            os.path.join(self.tmpdir, "guard.jsonl"),
        )
        return lock_path

    def test_early_guard_toggle_off_before_pmic_mutation_writes_off_state(self) -> None:
        self._configure_real_guard_args()
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        # Pre-seed stale paused telemetry to catch missing "off" write on early stop
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")

        res_on = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_on["ok"])
        pid = res_on["pid"]
        self._spawned_pids.append(pid)

        # Immediately stop without waiting for the first PMIC write
        res_off = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertEqual(res_off, {"ok": True})
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertFalse(deck_server._is_guard_pid_alive(pid))

        off_parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(len(off_parts), 3)
        self.assertEqual(off_parts[0], "off")
        self.assertTrue(off_parts[2].isdigit())
        self.assertEqual(deck_server.battery()["guard"], "off")

    def test_immediate_off_then_on_starts_healthy_daemon_holding_lock(self) -> None:
        lock_path = self._configure_real_guard_args()
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        res_on1 = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_on1["ok"])
        pid1 = res_on1["pid"]
        self._spawned_pids.append(pid1)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if state_file.is_file() and ctrl_file.read_text(encoding="utf-8").strip() == "0":
                break
            time.sleep(0.05)
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")

        # Rapid off -> on with zero delay between calls
        res_off = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertEqual(res_off, {"ok": True})
        self.assertFalse(deck_server._is_guard_pid_alive(pid1))

        res_on2 = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_on2["ok"])
        self.assertFalse(res_on2.get("already_running", False))
        pid2 = res_on2["pid"]
        self._spawned_pids.append(pid2)
        self.assertNotEqual(pid2, pid1)
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), pid2)

        # New daemon must stay alive, acquire SingleInstanceLock, and apply hysteresis
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if (
                ctrl_file.read_text(encoding="utf-8").strip() == "0"
                and state_file.is_file()
                and state_file.read_text(encoding="utf-8").split()[0] == "paused"
            ):
                break
            time.sleep(0.05)

        self.assertTrue(deck_server._is_guard_pid_alive(pid2))
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(deck_server.battery()["guard"], "paused")
        with self.assertRaises(LockBusyError):
            SingleInstanceLock(lock_path).acquire()

        # Clean stop releases lock and sets guard.state to off
        res_off2 = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertEqual(res_off2, {"ok": True})
        self.assertFalse(deck_server._is_guard_pid_alive(pid2))
        self.assertEqual(deck_server.battery()["guard"], "off")
        with SingleInstanceLock(lock_path):
            pass

    def test_unrelated_recycled_pid_ignored_by_liveness_off_and_on(self) -> None:
        self._configure_real_guard_args()
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"

        unrelated = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._spawned_pids.append(unrelated.pid)
        try:
            pid_file.write_text(f"{unrelated.pid}\n", encoding="utf-8")

            # Identity check must reject the unrelated process
            self.assertFalse(deck_server._is_guard_pid_alive(unrelated.pid))

            # guard_toggle OFF must NOT signal unrelated PID, must clear pid file and set off
            res_off = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
            self.assertEqual(res_off, {"ok": True})
            self.assertIsNone(unrelated.poll())
            self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
            self.assertEqual(state_file.read_text(encoding="utf-8").split()[0], "off")

            # guard_toggle ON must not treat unrelated PID as already_running
            pid_file.write_text(f"{unrelated.pid}\n", encoding="utf-8")
            res_on = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )
            self.assertTrue(res_on["ok"])
            self.assertFalse(res_on.get("already_running", False))
            guard_pid = res_on["pid"]
            self._spawned_pids.append(guard_pid)
            self.assertNotEqual(guard_pid, unrelated.pid)
            self.assertIsNone(unrelated.poll())
            self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), guard_pid)

            res_stop = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
            self.assertEqual(res_stop, {"ok": True})
            self.assertIsNone(unrelated.poll())
        finally:
            if unrelated.poll() is None:
                unrelated.kill()
                unrelated.wait(timeout=5.0)

    def test_guard_toggle_off_timeout_preserves_pid_and_returns_error_without_sigkill(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        pid_file.write_text("43210\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")

        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True), \
             mock.patch.object(deck_server.os, "kill") as mock_kill, \
             mock.patch.object(deck_server, "GUARD_STOP_TIMEOUT", 0.08), \
             mock.patch.object(deck_server, "GUARD_STOP_POLL_INTERVAL", 0.01):
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )

        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["err"])
        self.assertEqual(res["pid"], 43210)
        # Must only send SIGTERM, never escalate to SIGKILL
        mock_kill.assert_called_once_with(43210, signal.SIGTERM)
        # PID file and state must remain intact on timeout
        self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "43210")
        self.assertEqual(state_file.read_text(encoding="utf-8").split()[0], "paused")

    def test_guard_toggle_off_preserves_standby_on_pmic_restore_failure(self) -> None:
        self._configure_real_guard_args()
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        res_on = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_on["ok"])
        pid = res_on["pid"]
        self._spawned_pids.append(pid)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if state_file.is_file() and ctrl_file.read_text(encoding="utf-8").strip() == "0":
                break
            time.sleep(0.05)
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")

        # Make PMIC node read-only so restore fails during shutdown
        os.chmod(ctrl_file, 0o444)
        try:
            res_off = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
            self.assertEqual(res_off, {"ok": True})
            self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
            self.assertFalse(deck_server._is_guard_pid_alive(pid))
            self.assertEqual(state_file.read_text(encoding="utf-8").split()[0], "standby")
            self.assertEqual(deck_server.battery()["guard"], "standby")
        finally:
            os.chmod(ctrl_file, 0o644)

    def test_guard_toggle_serializes_concurrent_off_and_on(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        pid_file.write_text("55555\n", encoding="utf-8")
        events = []
        off_waiting = threading.Event()
        release_off = threading.Event()

        def fake_wait(pid, timeout=None, poll_interval=None):
            events.append("off_wait_start")
            off_waiting.set()
            release_off.wait(timeout=5.0)
            events.append("off_wait_done")
            return True

        fake_proc = mock.MagicMock()
        fake_proc.pid = 66666
        fake_proc.poll.return_value = None

        def fake_popen(cmd, *args, **kwargs):
            events.append("on_popen")
            if "--ready-file" in cmd:
                ready_path = cmd[cmd.index("--ready-file") + 1]
                Path(ready_path).write_text(
                    json.dumps({"status": "ok", "reason": None, "mode": "paused", "pid": 66666}),
                    encoding="utf-8",
                )
            return fake_proc

        results = {}

        with mock.patch.object(deck_server, "_is_guard_pid_alive", side_effect=lambda p: p in (55555, 66666)), \
             mock.patch.object(deck_server.os, "kill"), \
             mock.patch.object(deck_server, "_wait_for_guard_exit", side_effect=fake_wait), \
             mock.patch.object(deck_server.subprocess, "Popen", side_effect=fake_popen):
            t_off = threading.Thread(
                target=lambda: results.__setitem__(
                    "off",
                    deck_server.do_action(
                        {"action": "guard_toggle", "value": "off"}, auth_token=self.token
                    ),
                )
            )
            t_on = threading.Thread(
                target=lambda: results.__setitem__(
                    "on",
                    deck_server.do_action(
                        {"action": "guard_toggle", "value": "on"}, auth_token=self.token
                    ),
                )
            )
            t_off.start()
            self.assertTrue(off_waiting.wait(timeout=2.0))
            t_on.start()
            time.sleep(0.05)
            # ON must still be blocked on _GUARD_TOGGLE_LOCK while OFF waits
            self.assertEqual(events, ["off_wait_start"])
            release_off.set()
            t_off.join(timeout=5.0)
            t_on.join(timeout=5.0)

        self.assertEqual(events, ["off_wait_start", "off_wait_done", "on_popen"])
        self.assertEqual(results["off"], {"ok": True})
        self.assertEqual(results["on"], {"ok": True, "pid": 66666})

    def _get_dead_pid(self) -> str:
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=5.0)
        return str(dead_proc.pid)

    def test_dead_pid_guard_toggle_off_restores_paused_charging_enabled(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        deck_server.GUARD_EXTRA_ARGS = ("--lock-path", lock_path)
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")
        ctrl_file.write_text("0\n", encoding="utf-8")

        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )

        self.assertEqual(res, {"ok": True})
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(parts[0], "off")
        self.assertEqual(parts[1], "85")
        self.assertEqual(deck_server.battery()["guard"], "off")
        self.assertIn(("CTRL", "guard OFF"), self.events)

    def test_dead_pid_guard_toggle_off_restores_input_suspend_controls(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        deck_server.GUARD_EXTRA_ARGS = (
            f"--sys-root={self.sys_root}",
            f"--lock-path={lock_path}",
        )
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        bat_suspend = self.sys_root / "class" / "power_supply" / "battery" / "input_suspend"
        usb_suspend = self.sys_root / "class" / "power_supply" / "usb" / "input_suspend"
        _write_node(bat_suspend, "1\n", 0o644)
        _write_node(usb_suspend, "1\n", 0o644)
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")

        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )

        self.assertEqual(res, {"ok": True})
        self.assertEqual(bat_suspend.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(usb_suspend.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "off")
        self.assertIn(("CTRL", "guard OFF"), self.events)

    def test_dead_pid_guard_toggle_off_readonly_pmic_reports_standby(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        deck_server.GUARD_EXTRA_ARGS = ("--lock-path", lock_path)
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")
        ctrl_file.write_text("0\n", encoding="utf-8")
        os.chmod(ctrl_file, 0o444)

        try:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
        finally:
            os.chmod(ctrl_file, 0o644)

        self.assertFalse(res["ok"])
        self.assertIn("err", res)
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
        parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(parts[0], "standby")
        self.assertEqual(parts[1], "85")
        self.assertNotIn(("CTRL", "guard OFF"), self.events)

    def test_dead_pid_guard_toggle_off_rejects_when_guard_lock_busy(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        deck_server.GUARD_EXTRA_ARGS = ("--lock-path", lock_path)
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")
        ctrl_file.write_text("0\n", encoding="utf-8")

        holder = SingleInstanceLock(lock_path)
        holder.acquire()
        try:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
        finally:
            holder.release()

        self.assertFalse(res["ok"])
        self.assertIn("err", res)
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        self.assertNotIn(("CTRL", "guard OFF"), self.events)

    def test_dead_pid_guard_toggle_off_noop_when_already_enabled_or_missing_sysfs(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        deck_server.GUARD_EXTRA_ARGS = ("--lock-path", lock_path)
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"

        # Case 1: charging_enabled is already 1
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        ctrl_file.write_text("1\n", encoding="utf-8")
        res_enabled = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertEqual(res_enabled, {"ok": True})
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "off")

        # Case 2: missing /sys/class/power_supply/battery directory (dev host / chroot)
        self.events.clear()
        empty_sys = Path(self.tmpdir) / "empty_sys"
        empty_sys.mkdir(parents=True, exist_ok=True)
        deck_server.B = str(empty_sys / "class" / "power_supply" / "battery")
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        res_missing = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertEqual(res_missing, {"ok": True})
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "off")
        self.assertIn(("CTRL", "guard OFF"), self.events)

    def test_dead_pid_guard_toggle_off_zero_current_max_refuses_to_invent_limit(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        deck_server.GUARD_EXTRA_ARGS = ("--lock-path", lock_path)
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"
        curr_file = self.sys_root / "class" / "power_supply" / "battery" / "constant_charge_current_max"
        ctrl_file.unlink()
        _write_node(curr_file, "0\n", 0o644)

        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")

        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )

        self.assertFalse(res["ok"])
        self.assertIn("constant_charge_current_max", res["err"])
        self.assertEqual(curr_file.read_text(encoding="utf-8").strip(), "0")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        self.assertNotIn(("CTRL", "guard OFF"), self.events)

    def test_guard_toggle_on_unavailable_sysfs_returns_error_and_writes_standby(self) -> None:
        missing_sys = os.path.join(self.tmpdir, "missing_sys")
        deck_server.GUARD_EXTRA_ARGS = (
            "--interval",
            "0.1",
            "--sys-root",
            missing_sys,
            "--proc-root",
            str(self.proc_root),
            "--lock-path",
            os.path.join(self.tmpdir, "guard.lock"),
            "--log-path",
            os.path.join(self.tmpdir, "guard.jsonl"),
        )
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("off 75 1700000000\n", encoding="utf-8")

        t0 = time.monotonic()
        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        elapsed = time.monotonic() - t0

        self.assertFalse(res["ok"])
        self.assertIn("STANDBY_SYSFS_UNAVAILABLE", res["err"])
        self.assertLess(elapsed, 2.0)
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])
        self.assertTrue(
            any("STANDBY_SYSFS_UNAVAILABLE" in msg for kind, msg in self.events if kind == "CTRL")
        )

    def test_guard_toggle_on_readonly_pmic_returns_error_and_writes_standby(self) -> None:
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"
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
        state_file.write_text("off 85 1700000000\n", encoding="utf-8")
        os.chmod(ctrl_file, 0o444)
        try:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )
        finally:
            os.chmod(ctrl_file, 0o644)

        self.assertFalse(res["ok"])
        self.assertIn("STANDBY_NO_WRITABLE_PMIC", res["err"])
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])

    def test_guard_toggle_on_unreadable_telemetry_returns_error_and_writes_standby(self) -> None:
        cap_file = self.sys_root / "class" / "power_supply" / "battery" / "capacity"
        cap_file.unlink()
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
        state_file.write_text("off 85 1700000000\n", encoding="utf-8")

        res = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )

        self.assertFalse(res["ok"])
        self.assertIn("STANDBY_UNREADABLE_TELEMETRY", res["err"])
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])

    def test_guard_toggle_on_startup_timeout_clears_pid_and_cleans_ready_file(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")

        fake_proc = mock.MagicMock()
        fake_proc.pid = 616161
        fake_proc.poll.return_value = None

        with mock.patch.object(deck_server, "GUARD_READY_TIMEOUT", 0.08), \
             mock.patch.object(deck_server, "GUARD_READY_POLL_INTERVAL", 0.01), \
             mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc):
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["err"])
        fake_proc.terminate.assert_called_once()
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])

    def test_guard_toggle_on_real_subprocess_timeout_reaps_child_and_allows_clean_retry(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        log_path = os.path.join(self.tmpdir, "guard.jsonl")
        child_pid_file = Path(self.tmpdir) / "slow_child.pid"
        slow_flag = Path(self.tmpdir) / "slow.flag"
        slow_flag.write_text("1\n", encoding="utf-8")

        wrapper = Path(self.tmpdir) / "slow_battery_guard.py"
        wrapper.write_text(
            "\n".join(
                [
                    "import os, sys, time",
                    f"sys.path.insert(0, {str(REPO_ROOT)!r})",
                    "from pathlib import Path",
                    "from deck.lab.power_profile import battery_guard as bg",
                    "_orig_probe = bg.probe_power_supplies",
                    "def _slow_probe(*args, **kwargs):",
                    f"    if Path({str(slow_flag)!r}).exists():",
                    f"        Path({str(child_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')",
                    "        time.sleep(0.7)",
                    "    return _orig_probe(*args, **kwargs)",
                    "bg.probe_power_supplies = _slow_probe",
                    "sys.exit(bg.main())",
                ]
            )
            + "\n",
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
            lock_path,
            "--log-path",
            log_path,
        )
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")
        state_file.write_text("paused 85 1700000000\n", encoding="utf-8")

        with mock.patch.object(deck_server, "GUARD_SCRIPT", str(wrapper)), \
             mock.patch.object(deck_server, "GUARD_READY_TIMEOUT", 0.45), \
             mock.patch.object(deck_server, "GUARD_READY_POLL_INTERVAL", 0.01):
            res_timeout = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertFalse(res_timeout["ok"])
        self.assertIn("timed out", res_timeout["err"])
        self.assertTrue(child_pid_file.exists())
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self._spawned_pids.append(child_pid)

        # Child must be fully dead and reaped (not alive and not a zombie)
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        self.assertFalse(Path(f"/proc/{child_pid}").exists())
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertEqual(state_file.read_text(encoding="utf-8").strip().split()[0], "standby")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])

        # Immediate retry must succeed cleanly without STANDBY_LOCK_CONTENTION
        slow_flag.unlink()
        res_retry = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_retry["ok"], f"retry failed: {res_retry}")
        retry_pid = res_retry["pid"]
        self._spawned_pids.append(retry_pid)
        try:
            self.assertNotIn("STANDBY_LOCK_CONTENTION", str(res_retry))
            leftovers_after = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
            self.assertEqual(leftovers_after, [])
        finally:
            res_off = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )
            self.assertTrue(res_off["ok"], f"guard off failed: {res_off}")

    def test_guard_toggle_on_real_subprocess_timeout_sigkill_fallback_reaps_child(self) -> None:
        lock_path = os.path.join(self.tmpdir, "guard.lock")
        child_pid_file = Path(self.tmpdir) / "stubborn_child.pid"
        stubborn = Path(self.tmpdir) / "stubborn_guard.py"
        stubborn.write_text(
            "\n".join(
                [
                    "import os, signal, sys, time",
                    f"sys.path.insert(0, {str(REPO_ROOT)!r})",
                    "from pathlib import Path",
                    "from deck.lab.power_profile.io_utils import SingleInstanceLock",
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
                    f"lock = SingleInstanceLock({lock_path!r})",
                    "lock.acquire()",
                    f"Path({str(child_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')",
                    "while True:",
                    "    time.sleep(0.5)",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")

        with mock.patch.object(deck_server, "GUARD_SCRIPT", str(stubborn)), \
             mock.patch.object(deck_server, "GUARD_READY_TIMEOUT", 0.45), \
             mock.patch.object(deck_server, "GUARD_READY_POLL_INTERVAL", 0.01), \
             mock.patch.object(deck_server, "GUARD_ABORT_TERM_TIMEOUT", 0.1), \
             mock.patch.object(deck_server, "GUARD_ABORT_KILL_TIMEOUT", 1.0):
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["err"])
        self.assertTrue(child_pid_file.exists())
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self._spawned_pids.append(child_pid)

        # Must be killed via SIGKILL fallback and reaped before returning
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        self.assertFalse(Path(f"/proc/{child_pid}").exists())
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])
        # Lock must be released immediately after SIGKILL + reap
        with SingleInstanceLock(lock_path):
            pass

    def test_guard_toggle_on_non_ok_ready_lingering_child_is_reaped(self) -> None:
        child_pid_file = Path(self.tmpdir) / "linger_child.pid"
        linger = Path(self.tmpdir) / "lingering_standby_guard.py"
        linger.write_text(
            "\n".join(
                [
                    "import json, os, sys, time",
                    "from pathlib import Path",
                    f"Path({str(child_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')",
                    "ready_idx = sys.argv.index('--ready-file') + 1",
                    "ready_path = sys.argv[ready_idx]",
                    "Path(ready_path).write_text(",
                    "    json.dumps({'status': 'standby', 'reason': 'STANDBY_LINGER_TEST'}),",
                    "    encoding='utf-8',",
                    ")",
                    "time.sleep(30.0)",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        pid_file.write_text(f"{self._get_dead_pid()}\n", encoding="utf-8")

        with mock.patch.object(deck_server, "GUARD_SCRIPT", str(linger)), \
             mock.patch.object(deck_server, "GUARD_READY_TIMEOUT", 1.0), \
             mock.patch.object(deck_server, "GUARD_READY_POLL_INTERVAL", 0.01), \
             mock.patch.object(deck_server, "GUARD_ABORT_TERM_TIMEOUT", 0.5):
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertFalse(res["ok"])
        self.assertIn("STANDBY_LINGER_TEST", res["err"])
        self.assertTrue(child_pid_file.exists())
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        self._spawned_pids.append(child_pid)

        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        self.assertFalse(Path(f"/proc/{child_pid}").exists())
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        leftovers = [f for f in os.listdir(self.sent_dir) if f.startswith(".guard-ready-")]
        self.assertEqual(leftovers, [])

    def test_battery_reports_standby_when_guard_pid_missing_or_dead(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        dead_pid = self._get_dead_pid()

        for active_token in ("paused", "charging"):
            state_file.write_text(f"{active_token} 80 1700000000\n", encoding="utf-8")

            # Missing guard-daemon.pid -> standby
            if pid_file.exists():
                pid_file.unlink()
            self.assertEqual(deck_server.battery()["guard"], "standby")

            # Empty guard-daemon.pid -> standby
            pid_file.write_text("", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "standby")

            # Dead PID -> standby
            pid_file.write_text(f"{dead_pid}\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "standby")

            # Unrelated live PID (not battery_guard.py) -> standby
            pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "standby")

            # Verified live guard PID -> preserves active guard token
            pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
            with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True):
                self.assertEqual(deck_server.battery()["guard"], active_token)

        # Non-active state token ('off') is preserved even when pid file is empty
        state_file.write_text("off 80 1700000000\n", encoding="utf-8")
        pid_file.write_text("", encoding="utf-8")
        self.assertEqual(deck_server.battery()["guard"], "off")

    def test_guard_sh_shim_launches_single_instance_nonblocking_and_stops_via_toggle(self) -> None:
        guard_sh = REPO_ROOT / "boot" / "guard.sh"
        self.assertTrue(guard_sh.is_file())
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        state_file = Path(self.sent_dir) / "guard.state"
        ctrl_file = self.sys_root / "class" / "power_supply" / "battery" / "charging_enabled"
        lock_path = os.path.join(self.tmpdir, "guard_shim.lock")
        log_path = os.path.join(self.tmpdir, "guard_shim.jsonl")

        # Configure subpath-only sysfs mount in /proc/mounts to verify full end-to-end flow
        bat_subpath = str(self.sys_root / "class" / "power_supply" / "battery")
        (self.proc_root / "mounts").write_text(
            f"proc /proc proc rw,relatime 0 0\n"
            f"sysfs {bat_subpath} sysfs rw,relatime 0 0\n",
            encoding="utf-8",
        )

        env = os.environ.copy()
        env.pop("DECK_LAB_POWER_PROFILE", None)
        env["GUARD_PYTHON"] = sys.executable
        env["GUARD_SCRIPT"] = str(REPO_ROOT / "deck" / "lab" / "power_profile" / "battery_guard.py")
        env["GUARD_STATE_DIR"] = self.sent_dir
        env["GUARD_PID_FILE"] = str(pid_file)
        env["GUARD_STATE_FILE"] = str(state_file)

        shim_cmd = [
            "sh",
            str(guard_sh),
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
        ]

        # 1. Running guard.sh via subprocess.run must return exit code 0 promptly without blocking
        t0 = time.monotonic()
        proc = subprocess.run(
            shim_cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertLess(elapsed, 3.0)
        self.assertTrue(pid_file.is_file())
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        self._spawned_pids.append(pid)

        # Wait for battery_guard.py to apply hysteresis (85% -> paused, charging_enabled=0)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if state_file.is_file() and ctrl_file.read_text(encoding="utf-8").strip() == "0":
                break
            time.sleep(0.05)

        self.assertTrue(deck_server._is_guard_pid_alive(pid))
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "0")
        parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0], "paused")
        self.assertEqual(parts[1], "85")
        self.assertTrue(parts[2].isdigit())

        # 2. Second invocation of guard.sh must not spawn a duplicate instance
        proc2 = subprocess.run(
            shim_cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), pid)

        # 3. Toggling guard_toggle off in deck_server.py stops the guard cleanly and writes atomic off state
        res_off = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertEqual(res_off, {"ok": True})
        self.assertFalse(deck_server._is_guard_pid_alive(pid))
        self.assertEqual(pid_file.read_text(encoding="utf-8"), "")
        self.assertEqual(ctrl_file.read_text(encoding="utf-8").strip(), "1")
        off_parts = state_file.read_text(encoding="utf-8").strip().split()
        self.assertEqual(len(off_parts), 3)
        self.assertEqual(off_parts[0], "off")
        self.assertEqual(off_parts[1], "85")
        self.assertTrue(off_parts[2].isdigit())

    def test_guard_sh_shim_refuses_symlink_pid_file(self) -> None:
        guard_sh = REPO_ROOT / "boot" / "guard.sh"
        decoy = Path(self.tmpdir) / "decoy.pid"
        decoy.write_text("original\n", encoding="utf-8")
        sym_pid = Path(self.sent_dir) / "guard-daemon.pid"
        os.symlink(decoy, sym_pid)

        env = os.environ.copy()
        env["GUARD_PYTHON"] = sys.executable
        env["GUARD_SCRIPT"] = str(REPO_ROOT / "deck" / "lab" / "power_profile" / "battery_guard.py")
        env["GUARD_PID_FILE"] = str(sym_pid)
        env["GUARD_STATE_FILE"] = str(Path(self.sent_dir) / "guard.state")

        proc = subprocess.run(
            ["sh", str(guard_sh)],
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("symlink", proc.stderr)
        self.assertEqual(decoy.read_text(encoding="utf-8"), "original\n")


if __name__ == "__main__":
    unittest.main()
