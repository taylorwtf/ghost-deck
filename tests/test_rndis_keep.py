import errno
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rndis_keep


def _wait_for_pid_file(path, expected_pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    expected = f"{expected_pid}\n"
    while time.monotonic() < deadline:
        if os.path.exists(path):
            with open(path, "r", encoding="ascii") as fh:
                if fh.read() == expected:
                    return True
        time.sleep(0.05)
    return False


class TestLaunchKeepScript(unittest.TestCase):
    def test_launch_keep_removes_mkdir_lock_and_preserves_launch_contract(self):
        script_path = os.path.join(DECK_DIR, "launch_keep.sh")
        with open(script_path, "r", encoding="utf-8") as fh:
            content = fh.read()

        self.assertNotIn("/tmp/rndis_keep.lock", content)
        self.assertNotIn("rndis_keep.lock", content)
        self.assertIn('LOG_DIR="/root/deck/logs"', content)
        self.assertIn('LOG="$LOG_DIR/deck.log"', content)
        self.assertIn(
            'setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> "$LOG" 2>&1 < /dev/null &',
            content,
        )
        self.assertIn("echo LAUNCH-KEEP-DONE", content)

        syntax = subprocess.run(["sh", "-n", script_path], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)


class TestRndisKeepLocking(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="rndis_keep_test_")
        self.lock_dir = os.path.join(self.tmpdir.name, "run")
        self.lock_path = os.path.join(self.lock_dir, "rndis_keep.lock")
        self.bin_dir = os.path.join(self.tmpdir.name, "bin")
        os.makedirs(self.bin_dir, exist_ok=True)
        fake_ip = os.path.join(self.bin_dir, "ip")
        with open(fake_ip, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 1\n")
        os.chmod(fake_ip, 0o755)
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.tmpdir.cleanup()

    def _spawn_rndis_keep(self):
        env = os.environ.copy()
        env["RNDIS_KEEP_LOCK_PATH"] = self.lock_path
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(DECK_DIR, "rndis_keep.py")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        return proc

    def test_acquire_lock_creates_0700_dir_and_writes_pid(self):
        fd = rndis_keep.acquire_lock(self.lock_path)
        self.assertIsNotNone(fd)
        try:
            dir_mode = stat.S_IMODE(os.stat(self.lock_dir).st_mode)
            self.assertEqual(dir_mode, 0o700)
            file_mode = stat.S_IMODE(os.lstat(self.lock_path).st_mode)
            self.assertEqual(file_mode, 0o600)
            with open(self.lock_path, "r", encoding="ascii") as fh:
                self.assertEqual(fh.read(), f"{os.getpid()}\n")
        finally:
            os.close(fd)

    def test_acquire_lock_refuses_symlink_with_eloop_and_preserves_target(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        canary = os.path.join(self.tmpdir.name, "rndis_canary.txt")
        sentinel = "CANARY-ORIGINAL\n"
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write(sentinel)

        os.symlink(canary, self.lock_path)

        with self.assertRaises(OSError) as ctx:
            rndis_keep.acquire_lock(self.lock_path)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)

    def test_acquire_lock_refuses_dangling_symlink_with_eloop(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        nonexistent = os.path.join(self.tmpdir.name, "rndis_nonexistent.txt")
        os.symlink(nonexistent, self.lock_path)

        with self.assertRaises(OSError) as ctx:
            rndis_keep.acquire_lock(self.lock_path)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.exists(nonexistent))

    def test_main_exits_nonzero_and_logs_on_symlink_lock(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        canary = os.path.join(self.tmpdir.name, "rndis_main_canary.txt")
        sentinel = "RNDIS-MAIN-CANARY\n"
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write(sentinel)
        os.symlink(canary, self.lock_path)

        with self.assertLogs("rndis_keep", level="ERROR") as logs:
            rc = rndis_keep.main(lock_path=self.lock_path)
        self.assertEqual(rc, 1)
        self.assertTrue(any("failed to open lockfile" in msg for msg in logs.output))

        env = os.environ.copy()
        env["RNDIS_KEEP_LOCK_PATH"] = self.lock_path
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        res = subprocess.run(
            [sys.executable, "-u", os.path.join(DECK_DIR, "rndis_keep.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("failed to open lockfile", res.stderr)

        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)

    def test_duplicate_instance_exits_zero_without_truncating_pid(self):
        first = self._spawn_rndis_keep()
        self.assertTrue(
            _wait_for_pid_file(self.lock_path, first.pid),
            "First rndis_keep.py instance did not write its PID to the lock file",
        )

        env = os.environ.copy()
        env["RNDIS_KEEP_LOCK_PATH"] = self.lock_path
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        second = subprocess.run(
            [sys.executable, "-u", os.path.join(DECK_DIR, "rndis_keep.py")],
            env=env,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(second.returncode, 0)
        self.assertIsNone(first.poll(), "First instance should still be running")

        with open(self.lock_path, "r", encoding="ascii") as fh:
            self.assertEqual(fh.read(), f"{first.pid}\n")

    def test_lock_recovers_after_sigkill_crash(self):
        first = self._spawn_rndis_keep()
        self.assertTrue(
            _wait_for_pid_file(self.lock_path, first.pid),
            "First rndis_keep.py instance did not acquire lock",
        )

        os.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=5)

        second = self._spawn_rndis_keep()
        self.assertTrue(
            _wait_for_pid_file(self.lock_path, second.pid),
            "Second rndis_keep.py instance did not recover lock after SIGKILL",
        )
        self.assertIsNone(second.poll())

    def test_sigterm_exits_promptly_and_releases_lock(self):
        status_path = os.path.join(self.lock_dir, "rndis_keep.status.json")
        env = os.environ.copy()
        env["RNDIS_KEEP_LOCK_PATH"] = self.lock_path
        env["RNDIS_KEEP_STATUS_PATH"] = status_path
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(DECK_DIR, "rndis_keep.py")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        self.assertTrue(
            _wait_for_pid_file(self.lock_path, proc.pid),
            "rndis_keep.py did not acquire lock before SIGTERM",
        )

        # Wait briefly so the daemon enters its interruptible poll_interval wait
        time.sleep(0.1)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=2.0)
        elapsed = time.monotonic() - t0

        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 1.0, f"SIGTERM exit took {elapsed:.3f}s (>= 1.0s)")

        # Lock file must be immediately acquirable after clean exit
        fd = rndis_keep.acquire_lock(self.lock_path)
        self.assertIsNotNone(fd, "Lock was not released after SIGTERM exit")
        os.close(fd)

    def test_legacy_rndis_keep_sh_removed(self):
        self.assertFalse(
            os.path.exists(os.path.join(DECK_DIR, "rndis_keep.sh")),
            "Legacy deck/rndis_keep.sh must be removed",
        )


class TestEnsureRndisInterface(unittest.TestCase):
    def test_missing_rndis0_skips_later_commands(self):
        with mock.patch.object(
            rndis_keep.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=["ip", "link", "show", "rndis0"],
                returncode=1,
                stdout=b"",
                stderr=b'Device "rndis0" does not exist.\n',
            ),
        ) as mock_run:
            result = rndis_keep.ensure_rndis_interface()

        self.assertFalse(result)
        self.assertEqual(mock_run.call_count, 1)
        mock_run.assert_called_once_with(
            ["ip", "link", "show", "rndis0"],
            capture_output=True,
            timeout=5,
        )

    def test_present_rndis0_without_ip_runs_all_commands_with_timeout(self):
        responses = [
            subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
            subprocess.CompletedProcess(["ip", "link", "set", "rndis0", "up"], 0, b"", b""),
            subprocess.CompletedProcess(["ip", "addr", "show", "dev", "rndis0"], 0, b"link/ether", b""),
            subprocess.CompletedProcess(["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"], 0, b"", b""),
        ]
        with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses) as mock_run:
            result = rndis_keep.ensure_rndis_interface()

        self.assertTrue(result)
        self.assertEqual(
            mock_run.call_args_list,
            [
                mock.call(["ip", "link", "show", "rndis0"], capture_output=True, timeout=5),
                mock.call(["ip", "link", "set", "rndis0", "up"], capture_output=True, timeout=5),
                mock.call(["ip", "addr", "show", "dev", "rndis0"], capture_output=True, timeout=5),
                mock.call(
                    ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                    capture_output=True,
                    timeout=5,
                ),
            ],
        )

    def test_present_rndis0_with_ip_already_assigned_skips_addr_add(self):
        responses = [
            subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
            subprocess.CompletedProcess(["ip", "link", "set", "rndis0", "up"], 0, b"", b""),
            subprocess.CompletedProcess(
                ["ip", "addr", "show", "dev", "rndis0"],
                0,
                b"    inet 10.77.77.2/24 scope global rndis0\n",
                b"",
            ),
        ]
        with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses) as mock_run:
            result = rndis_keep.ensure_rndis_interface()

        self.assertTrue(result)
        self.assertEqual(mock_run.call_count, 3)

    def test_timeout_is_caught_and_logged(self):
        with mock.patch.object(
            rndis_keep.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["ip", "link", "show", "rndis0"], timeout=5),
        ):
            with self.assertLogs("rndis_keep", level="WARNING") as logs:
                result = rndis_keep.ensure_rndis_interface()

        self.assertFalse(result)
        self.assertTrue(any("timed out" in msg for msg in logs.output))

    def test_unexpected_exception_is_caught_and_logged(self):
        with mock.patch.object(
            rndis_keep.subprocess,
            "run",
            side_effect=OSError("ip binary missing"),
        ):
            with self.assertLogs("rndis_keep", level="ERROR") as logs:
                result = rndis_keep.ensure_rndis_interface()

        self.assertFalse(result)
        self.assertTrue(any("ip binary missing" in msg for msg in logs.output))

    def test_false_positive_cidrs_trigger_addr_add(self):
        for fake_stdout in (
            b"    inet 10.77.77.20/24 brd 10.77.77.255 scope global rndis0\n",
            b"    inet 10.77.77.2/32 scope global rndis0\n",
            b"    inet 110.77.77.2/24 scope global rndis0\n",
            b"    inet 10.77.77.1/24 peer 10.77.77.2/24 scope global rndis0\n",
        ):
            with self.subTest(stdout=fake_stdout):
                with tempfile.TemporaryDirectory(prefix="rndis_cidr_") as td:
                    status_path = os.path.join(td, "run", "rndis_keep.status.json")
                    responses = [
                        subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
                        subprocess.CompletedProcess(["ip", "link", "set", "rndis0", "up"], 0, b"", b""),
                        subprocess.CompletedProcess(["ip", "addr", "show", "dev", "rndis0"], 0, fake_stdout, b""),
                        subprocess.CompletedProcess(
                            ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"], 0, b"", b""
                        ),
                    ]
                    with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses) as mock_run:
                        result = rndis_keep.ensure_rndis_interface(status_path=status_path)

                    self.assertTrue(result)
                    self.assertEqual(mock_run.call_count, 4)
                    self.assertEqual(
                        mock_run.call_args_list[3],
                        mock.call(
                            ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                            capture_output=True,
                            timeout=5,
                        ),
                    )
                    with open(status_path, "r", encoding="utf-8") as fh:
                        st = json.load(fh)
                    self.assertTrue(st["ok"])
                    self.assertTrue(st["interface_present"])
                    self.assertTrue(st["cidr_present"])
                    self.assertIsNone(st["last_error"])
                    self.assertIsNotNone(st["last_success_ts"])

    def test_ip_link_set_failure_logs_stderr_updates_status_and_returns_false(self):
        with tempfile.TemporaryDirectory(prefix="rndis_err_") as td:
            status_path = os.path.join(td, "run", "rndis_keep.status.json")
            responses = [
                subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
                subprocess.CompletedProcess(
                    ["ip", "link", "set", "rndis0", "up"],
                    2,
                    b"",
                    b"RTNETLINK answers: Operation not permitted\n",
                ),
            ]
            with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses) as mock_run:
                with self.assertLogs("rndis_keep", level="WARNING") as logs:
                    result = rndis_keep.ensure_rndis_interface(status_path=status_path)

            self.assertFalse(result)
            self.assertEqual(mock_run.call_count, 2)
            self.assertTrue(any("Operation not permitted" in m for m in logs.output))
            with open(status_path, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertFalse(st["ok"])
            self.assertTrue(st["interface_present"])
            self.assertFalse(st["cidr_present"])
            self.assertIn("Operation not permitted", st["last_error"])

    def test_ip_addr_add_failure_logs_stderr_updates_status_and_returns_false(self):
        with tempfile.TemporaryDirectory(prefix="rndis_err_") as td:
            status_path = os.path.join(td, "run", "rndis_keep.status.json")
            responses = [
                subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
                subprocess.CompletedProcess(["ip", "link", "set", "rndis0", "up"], 0, b"", b""),
                subprocess.CompletedProcess(["ip", "addr", "show", "dev", "rndis0"], 0, b"link/ether\n", b""),
                subprocess.CompletedProcess(
                    ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                    2,
                    b"",
                    b"RTNETLINK answers: Permission denied\n",
                ),
            ]
            with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses):
                with self.assertLogs("rndis_keep", level="WARNING") as logs:
                    result = rndis_keep.ensure_rndis_interface(status_path=status_path)

            self.assertFalse(result)
            self.assertTrue(any("Permission denied" in m for m in logs.output))
            with open(status_path, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertFalse(st["ok"])
            self.assertTrue(st["interface_present"])
            self.assertFalse(st["cidr_present"])
            self.assertIn("Permission denied", st["last_error"])

    def test_ip_addr_add_file_exists_race_rechecks_exact_cidr(self):
        with tempfile.TemporaryDirectory(prefix="rndis_race_") as td:
            status_path = os.path.join(td, "run", "rndis_keep.status.json")
            # Case 1: benign race where recheck confirms 10.77.77.2/24 is present
            responses_ok = [
                subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
                subprocess.CompletedProcess(["ip", "link", "set", "rndis0", "up"], 0, b"", b""),
                subprocess.CompletedProcess(["ip", "addr", "show", "dev", "rndis0"], 0, b"link/ether\n", b""),
                subprocess.CompletedProcess(
                    ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                    2,
                    b"",
                    b"RTNETLINK answers: File exists\n",
                ),
                subprocess.CompletedProcess(
                    ["ip", "addr", "show", "dev", "rndis0"],
                    0,
                    b"    inet 10.77.77.2/24 scope global rndis0\n",
                    b"",
                ),
            ]
            with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses_ok):
                self.assertTrue(rndis_keep.ensure_rndis_interface(status_path=status_path))
            with open(status_path, "r", encoding="utf-8") as fh:
                st_ok = json.load(fh)
            self.assertTrue(st_ok["ok"])
            self.assertTrue(st_ok["cidr_present"])
            self.assertIsNone(st_ok["last_error"])
            first_success_ts = st_ok["last_success_ts"]
            self.assertIsNotNone(first_success_ts)

            # Case 2: File exists but exact CIDR still absent -> must fail and preserve last_success_ts
            responses_fail = [
                subprocess.CompletedProcess(["ip", "link", "show", "rndis0"], 0, b"rndis0", b""),
                subprocess.CompletedProcess(["ip", "link", "set", "rndis0", "up"], 0, b"", b""),
                subprocess.CompletedProcess(["ip", "addr", "show", "dev", "rndis0"], 0, b"link/ether\n", b""),
                subprocess.CompletedProcess(
                    ["ip", "addr", "add", "10.77.77.2/24", "dev", "rndis0"],
                    2,
                    b"",
                    b"RTNETLINK answers: File exists\n",
                ),
                subprocess.CompletedProcess(
                    ["ip", "addr", "show", "dev", "rndis0"],
                    0,
                    b"    inet 10.77.77.2/32 scope global rndis0\n",
                    b"",
                ),
            ]
            with mock.patch.object(rndis_keep.subprocess, "run", side_effect=responses_fail):
                with self.assertLogs("rndis_keep", level="WARNING"):
                    self.assertFalse(rndis_keep.ensure_rndis_interface(status_path=status_path))
            with open(status_path, "r", encoding="utf-8") as fh:
                st_fail = json.load(fh)
            self.assertFalse(st_fail["ok"])
            self.assertFalse(st_fail["cidr_present"])
            self.assertEqual(st_fail["last_success_ts"], first_success_ts)
            self.assertIn("File exists", st_fail["last_error"])

    def test_status_file_permissions_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory(prefix="rndis_status_") as td:
            run_dir = os.path.join(td, "run")
            status_path = os.path.join(run_dir, "rndis_keep.status.json")
            rndis_keep.write_status({"ok": True}, status_path=status_path)

            self.assertEqual(stat.S_IMODE(os.stat(run_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(status_path).st_mode), 0o600)

            canary = os.path.join(td, "canary.json")
            with open(canary, "w", encoding="utf-8") as fh:
                fh.write("KEEP-ME\n")
            sym_status = os.path.join(run_dir, "sym.status.json")
            os.symlink(canary, sym_status)
            with self.assertRaises(OSError) as ctx:
                rndis_keep.write_status({"ok": False}, status_path=sym_status)
            self.assertEqual(ctx.exception.errno, errno.ELOOP)
            with open(canary, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "KEEP-ME\n")


if __name__ == "__main__":
    unittest.main()
