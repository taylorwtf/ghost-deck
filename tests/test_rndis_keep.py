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


class TestLaunchKeepScript(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="launch_keep_test_")
        self.script_path = os.path.join(DECK_DIR, "launch_keep.sh")
        self.dummy_py = os.path.join(self.tmpdir.name, "dummy_rndis.py")
        self.marker_file = os.path.join(self.tmpdir.name, "ran.marker")
        with open(self.dummy_py, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys\n"
                "print('DUMMY-RNDIS-OUTPUT', flush=True)\n"
                f"with open({self.marker_file!r}, 'w', encoding='utf-8') as m:\n"
                "    m.write('ok\\n')\n"
            )
        os.chmod(self.dummy_py, 0o700)

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_launch_keep(self, log_dir, log_path, expected_uid=None):
        if os.path.exists(self.marker_file):
            os.unlink(self.marker_file)
        env = os.environ.copy()
        env["LOG_DIR"] = log_dir
        env["LOG"] = log_path
        env["RNDIS_KEEP_SCRIPT"] = self.dummy_py
        env["PYTHON_BIN"] = sys.executable
        env["EXPECTED_UID"] = str(os.getuid() if expected_uid is None else expected_uid)
        proc = subprocess.run(
            ["sh", self.script_path],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not os.path.exists(self.marker_file):
            time.sleep(0.05)
        self.assertTrue(os.path.exists(self.marker_file), "dummy rndis script did not run")
        return proc

    def test_launch_keep_removes_mkdir_lock_and_preserves_launch_contract(self):
        with open(self.script_path, "r", encoding="utf-8") as fh:
            content = fh.read()

        self.assertNotIn("/tmp/rndis_keep.lock", content)
        self.assertNotIn("rndis_keep.lock", content)
        self.assertIn("/root/deck/logs", content)
        self.assertIn("deck.log", content)
        self.assertIn("/root/deck/rndis_keep.py", content)
        self.assertIn("echo LAUNCH-KEEP-DONE", content)

        syntax = subprocess.run(["sh", "-n", self.script_path], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

    def test_launch_keep_appends_to_trusted_log_and_prints_done(self):
        log_dir = os.path.join(self.tmpdir.name, "trusted_logs")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(log_dir, 0o700)
        log_path = os.path.join(log_dir, "deck.log")
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("EXISTING\n")
        os.chmod(log_path, 0o600)

        proc = self._run_launch_keep(log_dir, log_path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
        with open(log_path, "r", encoding="utf-8") as fh:
            data = fh.read()
        self.assertIn("EXISTING\n", data)
        self.assertIn("DUMMY-RNDIS-OUTPUT", data)

    def test_launch_keep_falls_back_to_devnull_on_symlinked_log(self):
        log_dir = os.path.join(self.tmpdir.name, "sym_log_dir")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(log_dir, 0o700)
        canary = os.path.join(self.tmpdir.name, "canary.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("CANARY-INTACT\n")
        os.chmod(canary, 0o600)
        log_link = os.path.join(log_dir, "deck.log")
        os.symlink(canary, log_link)

        proc = self._run_launch_keep(log_dir, log_link)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "CANARY-INTACT\n")

    def test_launch_keep_falls_back_to_devnull_on_group_or_world_writable_log(self):
        for mode in (0o660, 0o666):
            with self.subTest(mode=oct(mode)):
                log_dir = os.path.join(self.tmpdir.name, f"perm_logs_{mode:o}")
                os.makedirs(log_dir, mode=0o700)
                os.chmod(log_dir, 0o700)
                log_path = os.path.join(log_dir, "deck.log")
                with open(log_path, "w", encoding="utf-8") as fh:
                    fh.write("UNTOUCHED\n")
                os.chmod(log_path, mode)

                proc = self._run_launch_keep(log_dir, log_path)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
                with open(log_path, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "UNTOUCHED\n")

    def test_launch_keep_falls_back_to_devnull_on_symlinked_or_writable_log_dir(self):
        real_dir = os.path.join(self.tmpdir.name, "real_target_dir")
        os.makedirs(real_dir, mode=0o700)
        os.chmod(real_dir, 0o700)
        target_log = os.path.join(real_dir, "deck.log")
        with open(target_log, "w", encoding="utf-8") as fh:
            fh.write("DIR-CANARY\n")
        os.chmod(target_log, 0o600)

        sym_dir = os.path.join(self.tmpdir.name, "sym_logs")
        os.symlink(real_dir, sym_dir)
        proc = self._run_launch_keep(sym_dir, os.path.join(sym_dir, "deck.log"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
        with open(target_log, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "DIR-CANARY\n")

        os.chmod(real_dir, 0o777)
        try:
            proc = self._run_launch_keep(real_dir, target_log)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
            with open(target_log, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "DIR-CANARY\n")
        finally:
            os.chmod(real_dir, 0o700)

    def test_launch_keep_falls_back_to_devnull_on_wrong_uid(self):
        if os.getuid() == 0:
            self.skipTest("requires non-root uid")
        log_dir = os.path.join(self.tmpdir.name, "uid_logs")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(log_dir, 0o700)
        log_path = os.path.join(log_dir, "deck.log")
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("UID-CANARY\n")
        os.chmod(log_path, 0o600)

        proc = self._run_launch_keep(log_dir, log_path, expected_uid=0)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
        with open(log_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "UID-CANARY\n")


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
            with open(self.lock_path, "r", encoding="ascii") as fh:
                self.assertEqual(fh.read(), f"{os.getpid()}\n")
        finally:
            os.close(fd)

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

    def test_acquire_lock_refuses_symlinked_lockfile_with_eloop_and_preserves_target(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        canary = os.path.join(self.tmpdir.name, "lock_canary.txt")
        sentinel = "CANARY-DO-NOT-TRUNCATE\n"
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write(sentinel)
        os.chmod(canary, 0o644)

        os.symlink(canary, self.lock_path)
        with self.assertRaises(OSError) as ctx:
            rndis_keep.acquire_lock(self.lock_path)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)
        self.assertEqual(stat.S_IMODE(os.lstat(canary).st_mode), 0o644)

    def test_acquire_lock_refuses_dangling_symlinked_lockfile_with_eloop(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        nonexistent = os.path.join(self.tmpdir.name, "nonexistent_target.txt")
        os.symlink(nonexistent, self.lock_path)

        with self.assertRaises(OSError) as ctx:
            rndis_keep.acquire_lock(self.lock_path)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.exists(nonexistent))

    def test_acquire_lock_refuses_symlinked_lock_dir_with_eloop_and_preserves_mode(self):
        target_dir = os.path.join(self.tmpdir.name, "real_target_dir")
        os.makedirs(target_dir, mode=0o755)
        os.chmod(target_dir, 0o755)
        os.symlink(target_dir, self.lock_dir)

        with self.assertRaises(OSError) as ctx:
            rndis_keep.acquire_lock(self.lock_path)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(stat.S_IMODE(os.lstat(target_dir).st_mode), 0o755)
        self.assertFalse(os.path.exists(os.path.join(target_dir, "rndis_keep.lock")))

    def test_acquire_lock_refuses_dangling_symlinked_lock_dir_with_eloop(self):
        missing_target = os.path.join(self.tmpdir.name, "missing_lock_dir_target")
        os.symlink(missing_target, self.lock_dir)

        with self.assertRaises(OSError) as ctx:
            rndis_keep.acquire_lock(self.lock_path)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.exists(missing_target))

    def test_main_exits_nonzero_on_symlinked_lockfile(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        canary = os.path.join(self.tmpdir.name, "main_canary.txt")
        sentinel = "MAIN-CANARY-INTACT\n"
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write(sentinel)
        os.symlink(canary, self.lock_path)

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
        self.assertNotEqual(res.returncode, 0)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)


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
