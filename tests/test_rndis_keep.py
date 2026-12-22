import errno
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


class TestStage2RndisKeepLaunchContract(unittest.TestCase):
    def test_stage2_launches_rndis_keep_directly_and_retires_launch_keep_sh(self):
        legacy_script = os.path.join(DECK_DIR, "launch_keep.sh")
        self.assertFalse(
            os.path.exists(legacy_script),
            "deck/launch_keep.sh should be retired in favor of direct Stage 2 _s2_launch_py launch",
        )

        stage2_path = os.path.join(REPO_ROOT, "boot", "stage2-service.sh")
        with open(stage2_path, "r", encoding="utf-8") as fh:
            content = fh.read()

        self.assertNotIn("launch_keep.sh", content)
        self.assertIn("pgrep -f rndis_keep.py", content)
        self.assertIn('_s2_launch_py "rndis_keep" "/root/deck/rndis_keep.py" 1', content)

        syntax = subprocess.run(["sh", "-n", stage2_path], capture_output=True, text=True)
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


if __name__ == "__main__":
    unittest.main()
