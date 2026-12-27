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

    def _run_launch_keep_harness(
        self,
        tmpdir,
        *,
        stat_uid="0",
        stat_fail=False,
        extra_env=None,
        umask=None,
    ):
        deck_dir = os.path.join(tmpdir, "deck")
        mock_bin = os.path.join(tmpdir, "bin")
        os.makedirs(mock_bin, exist_ok=True)
        marker_file = os.path.join(tmpdir, "python_ran.marker")
        if os.path.exists(marker_file):
            os.remove(marker_file)

        fake_python = os.path.join(mock_bin, "python3")
        with open(fake_python, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/bin/sh\n"
                f"printf 'PY_STDOUT_MARKER\\n'\n"
                f"printf 'RAN:%s\\n' \"$*\" > \"{marker_file}\"\n"
            )
        os.chmod(fake_python, 0o755)

        fake_setsid = os.path.join(mock_bin, "setsid")
        with open(fake_setsid, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec \"$@\"\n")
        os.chmod(fake_setsid, 0o755)

        fake_stat = os.path.join(mock_bin, "stat")
        if stat_fail:
            with open(fake_stat, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 1\n")
        else:
            real_stat = "/usr/bin/stat" if os.path.exists("/usr/bin/stat") else "/bin/stat"
            with open(fake_stat, "w", encoding="utf-8") as fh:
                fh.write(
                    "#!/bin/sh\n"
                    f"if [ \"$1\" = \"-c\" ] && [ \"$2\" = \"%u\" ]; then printf '{stat_uid}\\n'; exit 0; fi\n"
                    f"exec \"{real_stat}\" \"$@\"\n"
                )
        os.chmod(fake_stat, 0o755)

        script_path = os.path.join(DECK_DIR, "launch_keep.sh")
        with open(script_path, "r", encoding="utf-8") as fh:
            content = fh.read()

        adapted = content.replace(
            "export PATH=/usr/bin:/bin:/usr/sbin:/sbin",
            f"export PATH={mock_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        )
        adapted = adapted.replace("/root/deck", deck_dir)
        adapted = adapted.replace("/usr/bin/python3", fake_python)

        harness_path = os.path.join(tmpdir, "launch_keep_harness.sh")
        with open(harness_path, "w", encoding="utf-8") as fh:
            fh.write(adapted)
        os.chmod(harness_path, 0o700)

        env = os.environ.copy()
        env.pop("DECK_KEEP_LOG", None)
        if extra_env:
            env.update(extra_env)

        proc = subprocess.run(
            ["sh", harness_path],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            umask=-1 if umask is None else umask,
        )
        deadline = time.monotonic() + 2.0
        while proc.returncode == 0 and not os.path.exists(marker_file) and time.monotonic() < deadline:
            time.sleep(0.05)
        return proc, marker_file

    def _setup_trusted_deck(self, tmpdir):
        deck_dir = os.path.join(tmpdir, "deck")
        os.makedirs(deck_dir, mode=0o700, exist_ok=True)
        os.chmod(deck_dir, 0o700)
        rndis_path = os.path.join(deck_dir, "rndis_keep.py")
        with open(rndis_path, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\n")
        os.chmod(rndis_path, 0o700)
        return deck_dir, rndis_path

    def test_launch_keep_refuses_symlinked_rndis_keep(self):
        with tempfile.TemporaryDirectory(prefix="lk_symlink_") as tmpdir:
            deck_dir, rndis_path = self._setup_trusted_deck(tmpdir)
            decoy = os.path.join(tmpdir, "decoy.py")
            with open(decoy, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\n")
            os.chmod(decoy, 0o700)
            os.remove(rndis_path)
            os.symlink(decoy, rndis_path)

            proc, marker = self._run_launch_keep_harness(tmpdir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertFalse(os.path.exists(marker))

    def test_launch_keep_refuses_writable_rndis_keep(self):
        with tempfile.TemporaryDirectory(prefix="lk_writable_") as tmpdir:
            _, rndis_path = self._setup_trusted_deck(tmpdir)
            os.chmod(rndis_path, 0o666)

            proc, marker = self._run_launch_keep_harness(tmpdir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertFalse(os.path.exists(marker))

    def test_launch_keep_refuses_non_root_rndis_keep(self):
        with tempfile.TemporaryDirectory(prefix="lk_nonroot_") as tmpdir:
            self._setup_trusted_deck(tmpdir)

            proc, marker = self._run_launch_keep_harness(tmpdir, stat_uid="1000")
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertFalse(os.path.exists(marker))

    def test_launch_keep_refuses_untrusted_parent_dir(self):
        with tempfile.TemporaryDirectory(prefix="lk_parent_") as tmpdir:
            deck_dir, _ = self._setup_trusted_deck(tmpdir)
            os.chmod(deck_dir, 0o777)

            proc, marker = self._run_launch_keep_harness(tmpdir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertFalse(os.path.exists(marker))

    def test_launch_keep_fails_closed_when_stat_fails(self):
        with tempfile.TemporaryDirectory(prefix="lk_stat_fail_") as tmpdir:
            self._setup_trusted_deck(tmpdir)

            proc, marker = self._run_launch_keep_harness(tmpdir, stat_fail=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertFalse(os.path.exists(marker))

    def test_launch_keep_falls_back_to_dev_null_for_symlinked_deck_log(self):
        with tempfile.TemporaryDirectory(prefix="lk_log_symlink_") as tmpdir:
            deck_dir, _ = self._setup_trusted_deck(tmpdir)
            log_dir = os.path.join(deck_dir, "logs")
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
            canary = os.path.join(tmpdir, "canary.txt")
            with open(canary, "w", encoding="utf-8") as fh:
                fh.write("CANARY_INTACT\n")
            os.chmod(canary, 0o600)
            os.symlink(canary, os.path.join(log_dir, "deck.log"))

            proc, marker = self._run_launch_keep_harness(tmpdir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertTrue(os.path.exists(marker))
            with open(canary, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "CANARY_INTACT\n")

    def test_launch_keep_honors_deck_keep_log_dev_null(self):
        with tempfile.TemporaryDirectory(prefix="lk_env_devnull_") as tmpdir:
            deck_dir, _ = self._setup_trusted_deck(tmpdir)
            log_dir = os.path.join(deck_dir, "logs")
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
            log_file = os.path.join(log_dir, "deck.log")
            with open(log_file, "w", encoding="utf-8") as fh:
                fh.write("EXISTING\n")
            os.chmod(log_file, 0o600)

            proc, marker = self._run_launch_keep_harness(
                tmpdir, extra_env={"DECK_KEEP_LOG": "/dev/null"}
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertTrue(os.path.exists(marker))
            with open(log_file, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "EXISTING\n")

    def test_launch_keep_creates_missing_deck_log_in_trusted_dir(self):
        with tempfile.TemporaryDirectory(prefix="lk_missing_log_") as tmpdir:
            deck_dir, _ = self._setup_trusted_deck(tmpdir)
            log_dir = os.path.join(deck_dir, "logs")
            log_file = os.path.join(log_dir, "deck.log")

            proc, marker = self._run_launch_keep_harness(tmpdir)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("LAUNCH-KEEP-DONE", proc.stdout)
            self.assertTrue(os.path.exists(marker))
            self.assertTrue(os.path.isfile(log_file))
            with open(log_file, "r", encoding="utf-8") as fh:
                self.assertIn("PY_STDOUT_MARKER", fh.read())

    def test_launch_keep_creates_0700_dir_and_0600_log_under_permissive_umask(self):
        for test_umask in (0o000, 0o002):
            with self.subTest(umask=oct(test_umask)):
                with tempfile.TemporaryDirectory(prefix="lk_umask_") as tmpdir:
                    deck_dir, _ = self._setup_trusted_deck(tmpdir)
                    log_dir = os.path.join(deck_dir, "logs")
                    log_file = os.path.join(log_dir, "deck.log")

                    proc1, marker1 = self._run_launch_keep_harness(
                        tmpdir, umask=test_umask
                    )
                    self.assertEqual(proc1.returncode, 0, proc1.stderr)
                    self.assertIn("LAUNCH-KEEP-DONE", proc1.stdout)
                    self.assertTrue(os.path.exists(marker1))
                    self.assertTrue(os.path.isdir(log_dir))
                    self.assertTrue(os.path.isfile(log_file))
                    self.assertEqual(stat.S_IMODE(os.stat(log_dir).st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(os.lstat(log_file).st_mode), 0o600)
                    with open(log_file, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read().count("PY_STDOUT_MARKER"), 1)

                    proc2, marker2 = self._run_launch_keep_harness(
                        tmpdir, umask=test_umask
                    )
                    self.assertEqual(proc2.returncode, 0, proc2.stderr)
                    self.assertIn("LAUNCH-KEEP-DONE", proc2.stdout)
                    self.assertTrue(os.path.exists(marker2))
                    self.assertEqual(stat.S_IMODE(os.lstat(log_file).st_mode), 0o600)
                    with open(log_file, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read().count("PY_STDOUT_MARKER"), 2)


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
