#!/usr/bin/env python3
"""Unit and integration tests for deck_server.py guard_toggle with battery_guard.py."""

from __future__ import annotations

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
        self._orig_lock = deck_server.GUARD_LOCK_PATH

        self.events = []
        deck_server.SENT = self.sent_dir
        deck_server.B = str(self.sys_root / "class" / "power_supply" / "battery")
        deck_server.AUTH_TOKEN = self.token
        deck_server.GUARD_EXTRA_ARGS = ()
        deck_server.GUARD_LOCK_PATH = os.path.join(self.tmpdir, "guard.lock")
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
        deck_server.GUARD_LOCK_PATH = self._orig_lock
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
        enabled_file = Path(self.sent_dir) / "guard.enabled"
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
        self.assertTrue(enabled_file.is_file())
        self.assertEqual(os.stat(enabled_file).st_mode & 0o022, 0)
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
        self.assertEqual(deck_server.battery()["guard"], "paused")

        # 2. Duplicate guard_toggle ON must not spawn a second process
        res_dup = deck_server.do_action(
            {"action": "guard_toggle", "value": "on"}, auth_token=self.token
        )
        self.assertTrue(res_dup["ok"])
        self.assertTrue(res_dup.get("already_running"))
        self.assertEqual(res_dup["pid"], pid)
        self.assertEqual(int(pid_file.read_text(encoding="utf-8").strip()), pid)
        self.assertTrue(enabled_file.is_file())

        # 3. Stop guard via guard_toggle OFF -> removes guard.enabled, SIGTERM restores PMIC, clears pid, writes off state
        res_off = deck_server.do_action(
            {"action": "guard_toggle", "value": "off"}, auth_token=self.token
        )
        self.assertTrue(res_off["ok"])
        self.assertFalse(enabled_file.exists())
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
        self.assertEqual(deck_server.battery()["guard"], "off")

    def test_guard_toggle_on_sets_opt_in_env_and_detached_flags(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 424242

        with mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc) as popen_mock:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["pid"], 424242)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args.args[0]
        kwargs = popen_mock.call_args.kwargs
        self.assertEqual(cmd[0], deck_server.GUARD_PYTHON_BIN)
        self.assertEqual(cmd[1], "-u")
        self.assertEqual(cmd[2], deck_server.GUARD_SCRIPT)
        self.assertIn("--guard-state-path", cmd)
        self.assertEqual(cmd[cmd.index("--guard-state-path") + 1], f"{self.sent_dir}/guard.state")
        self.assertEqual(kwargs["env"]["DECK_LAB_POWER_PROFILE"], "1")
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(
            (Path(self.sent_dir) / "guard-daemon.pid").read_text(encoding="utf-8").strip(),
            "424242",
        )
        enabled_file = Path(self.sent_dir) / "guard.enabled"
        self.assertTrue(enabled_file.is_file())
        self.assertEqual(os.stat(enabled_file).st_mode & 0o022, 0)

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
        with mock.patch.object(deck_server.subprocess, "Popen", return_value=fake_proc) as popen_mock:
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "on"}, auth_token=self.token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["pid"], 515151)
        popen_mock.assert_called_once()
        self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "515151")

    def test_guard_toggle_off_removes_enabled_marker_before_sigterm(self) -> None:
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        enabled_file = Path(self.sent_dir) / "guard.enabled"
        pid_file.write_text("43210\n", encoding="utf-8")
        enabled_file.write_text("1\n", encoding="utf-8")

        marker_existed_at_sigterm = []

        def fake_kill(pid, sig):
            marker_existed_at_sigterm.append((pid, sig, enabled_file.exists()))

        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True), \
             mock.patch.object(deck_server.os, "kill", side_effect=fake_kill):
            res = deck_server.do_action(
                {"action": "guard_toggle", "value": "off"}, auth_token=self.token
            )

        self.assertTrue(res["ok"])
        self.assertEqual(marker_existed_at_sigterm, [(43210, signal.SIGTERM, False)])
        self.assertFalse(enabled_file.exists())

    def test_battery_telemetry_live_lock_cmdline_and_staleness_checks(self) -> None:
        state_file = Path(self.sent_dir) / "guard.state"
        pid_file = Path(self.sent_dir) / "guard-daemon.pid"
        now_ts = int(time.time())

        # 1. Missing guard.state and no guard.enabled -> "off"
        self.assertEqual(deck_server.battery()["guard"], "off")

        # 2. Active state token with dead/missing process -> "stale"
        state_file.write_text(f"paused 85 {now_ts}\n", encoding="utf-8")
        self.assertEqual(deck_server.battery()["guard"], "stale")

        # 3. Active state token with live lock held + fresh timestamp -> "paused" / "charging"
        from deck.lab.runtime import acquire_exclusive_lock, release_exclusive_lock

        lock_fd = acquire_exclusive_lock(deck_server.GUARD_LOCK_PATH)
        self.assertIsNotNone(lock_fd)
        try:
            self.assertEqual(deck_server.battery()["guard"], "paused")
            state_file.write_text(f"charging 42 {now_ts}\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "charging")

            # 4. Live lock held, but timestamp > 90s old -> "stale"
            stale_ts = now_ts - 95
            state_file.write_text(f"paused 85 {stale_ts}\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "stale")

            # 5. Live lock held, but missing or malformed timestamp -> "stale"
            state_file.write_text("paused 85\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "stale")
            state_file.write_text("paused 85 not-a-ts\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "stale")

            # 6. Explicit "off" token always returns "off"
            state_file.write_text(f"off 85 {stale_ts}\n", encoding="utf-8")
            self.assertEqual(deck_server.battery()["guard"], "off")
        finally:
            release_exclusive_lock(lock_fd)

        # 7. Without lock held, live PID + matching /proc/<pid>/cmdline -> "paused";
        #    live PID with mismatched cmdline (recycled PID) -> "stale".
        state_file.write_text(f"paused 82 {now_ts}\n", encoding="utf-8")
        pid_file.write_text("12345\n", encoding="utf-8")
        fake_proc = Path(self.tmpdir) / "fake_proc"
        (fake_proc / "12345").mkdir(parents=True, exist_ok=True)
        (fake_proc / "12345" / "cmdline").write_bytes(
            b"\x00".join(
                [
                    b"/usr/bin/python3",
                    b"-u",
                    deck_server.GUARD_SCRIPT.encode("utf-8"),
                ]
            )
            + b"\x00"
        )
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True):
            self.assertEqual(
                deck_server._read_guard_telemetry(now=now_ts, proc_root=str(fake_proc)),
                "paused",
            )

        # Recycled PID running a different command -> "stale"
        (fake_proc / "12345" / "cmdline").write_bytes(b"/bin/sleep\x0060\x00")
        with mock.patch.object(deck_server, "_is_guard_pid_alive", return_value=True):
            self.assertEqual(
                deck_server._read_guard_telemetry(now=now_ts, proc_root=str(fake_proc)),
                "stale",
            )

        # 8. Honors POWER_PROFILE_GUARD_STATE_PATH env override
        override_state = Path(self.tmpdir) / "override_guard.state"
        override_state.write_text(f"off 50 {now_ts}\n", encoding="utf-8")
        with mock.patch.dict(
            os.environ, {"POWER_PROFILE_GUARD_STATE_PATH": str(override_state)}
        ):
            self.assertEqual(deck_server.battery()["guard"], "off")


if __name__ == "__main__":
    unittest.main()
