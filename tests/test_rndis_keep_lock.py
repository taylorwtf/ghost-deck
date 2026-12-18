import fcntl
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
RNDIS_KEEP_PY = os.path.join(DECK_DIR, "rndis_keep.py")
LAUNCH_KEEP_SH = os.path.join(DECK_DIR, "launch_keep.sh")

if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rndis_keep


def is_locked(lock_path):
    if not os.path.exists(lock_path):
        return False
    with open(lock_path, "a+") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False


def wait_until(predicate, timeout=5.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class TestRndisKeepLock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rndis_keep_lock_test_")
        self.lock_path = os.path.join(self.tmpdir, "rndis_keep.flock")
        self.bin_dir = os.path.join(self.tmpdir, "bin")
        os.makedirs(self.bin_dir)
        self.ip_log = os.path.join(self.tmpdir, "ip_calls.log")
        self._create_stub_ip()
        self.procs = []
        self.extra_pids = set()

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        for pid in list(self.extra_pids):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _create_stub_ip(self):
        stub_ip = os.path.join(self.bin_dir, "ip")
        with open(stub_ip, "w", encoding="utf-8") as f:
            f.write(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                f"with open({self.ip_log!r}, 'a', encoding='utf-8') as log:\n"
                "    log.write(f'{os.getppid()} ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                "if len(sys.argv) >= 3 and sys.argv[1] == 'addr' and sys.argv[2] == 'show':\n"
                "    sys.stdout.write('inet 10.77.77.2/24\\n')\n"
            )
        os.chmod(stub_ip, os.stat(stub_ip).st_mode | stat.S_IXUSR)

    def _subprocess_env(self):
        env = os.environ.copy()
        env["RNDIS_KEEP_LOCK_PATH"] = self.lock_path
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        return env

    def _start_daemon(self):
        proc = subprocess.Popen(
            [sys.executable, "-u", RNDIS_KEEP_PY],
            env=self._subprocess_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.procs.append(proc)
        return proc

    def _recorded_parent_pids(self):
        if not os.path.exists(self.ip_log):
            return set()
        pids = set()
        with open(self.ip_log, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split(" ", 1)
                if parts and parts[0].isdigit():
                    pids.add(int(parts[0]))
        return pids

    def test_acquire_lock_unit(self):
        fd1 = rndis_keep.acquire_lock(self.lock_path)
        self.assertIsNotNone(fd1)
        try:
            fd2 = rndis_keep.acquire_lock(self.lock_path)
            self.assertIsNone(fd2)
        finally:
            fd1.close()

        fd3 = rndis_keep.acquire_lock(self.lock_path)
        self.assertIsNotNone(fd3)
        fd3.close()

    def test_live_lock_contention(self):
        first = self._start_daemon()
        self.assertTrue(
            wait_until(lambda: is_locked(self.lock_path) and first.pid in self._recorded_parent_pids()),
            "First rndis_keep.py instance failed to acquire flock and run loop",
        )

        second = self._start_daemon()
        rc = second.wait(timeout=5)
        self.assertEqual(rc, 0, "Duplicate rndis_keep.py instance should exit cleanly with status 0")
        self.assertIsNone(first.poll(), "First rndis_keep.py instance should remain running")
        self.assertTrue(is_locked(self.lock_path))
        self.assertNotIn(second.pid, self._recorded_parent_pids())

    def test_restart_after_sigkill_crash(self):
        first = self._start_daemon()
        self.assertTrue(
            wait_until(lambda: is_locked(self.lock_path) and first.pid in self._recorded_parent_pids()),
            "First rndis_keep.py instance failed to start",
        )

        # Simulate an abrupt crash / cold reboot where no cleanup code runs.
        first.kill()
        first.wait(timeout=5)
        self.assertFalse(is_locked(self.lock_path), "Kernel should release flock immediately after SIGKILL")

        restarted = self._start_daemon()
        self.assertTrue(
            wait_until(lambda: is_locked(self.lock_path) and restarted.pid in self._recorded_parent_pids()),
            "Replacement rndis_keep.py instance failed to acquire lock after crash",
        )
        self.assertIsNone(restarted.poll())

    def test_concurrent_startup_serializes_to_single_instance(self):
        p1 = self._start_daemon()
        p2 = self._start_daemon()

        self.assertTrue(
            wait_until(lambda: (p1.poll() is not None) != (p2.poll() is not None)),
            "Exactly one of two concurrent instances should exit while the other stays running",
        )
        exited, running = (p1, p2) if p1.poll() is not None else (p2, p1)
        self.assertEqual(exited.returncode, 0)
        self.assertIsNone(running.poll())
        self.assertTrue(wait_until(lambda: is_locked(self.lock_path)))

    def test_launch_keep_script_syntax_and_legacy_lockdir_cleanup(self):
        # Verify the real deck/launch_keep.sh script passes POSIX sh syntax check
        # and uses rmdir cleanup rather than the old mkdir guard.
        syntax = subprocess.run(["sh", "-n", LAUNCH_KEEP_SH], capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, f"sh -n failed: {syntax.stderr}")

        with open(LAUNCH_KEEP_SH, "r", encoding="utf-8") as f:
            script_text = f.read()
        self.assertNotIn("mkdir /tmp/rndis_keep.lock", script_text)
        self.assertIn("rmdir /tmp/rndis_keep.lock", script_text)
        self.assertIn("setsid /usr/bin/python3 -u /root/deck/rndis_keep.py", script_text)
        self.assertIn("echo LAUNCH-KEEP-DONE", script_text)

        # Run a path-relocated copy of launch_keep.sh against a legacy lock directory.
        legacy_dir = os.path.join(self.tmpdir, "rndis_keep.lock")
        deck_log = os.path.join(self.tmpdir, "deck.log")
        os.mkdir(legacy_dir)

        relocated_script = os.path.join(self.tmpdir, "launch_keep.sh")
        relocated_text = (
            script_text.replace("/tmp/rndis_keep.lock", legacy_dir)
            .replace("/usr/bin/python3", sys.executable)
            .replace("/root/deck/rndis_keep.py", RNDIS_KEEP_PY)
            .replace("/data/local/deck.log", deck_log)
        )
        with open(relocated_script, "w", encoding="utf-8") as f:
            f.write(relocated_text)

        res1 = subprocess.run(
            ["sh", relocated_script],
            env=self._subprocess_env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertEqual(res1.stdout.strip(), "LAUNCH-KEEP-DONE")
        self.assertFalse(os.path.exists(legacy_dir), "Empty legacy lock directory should be removed")
        self.assertTrue(
            wait_until(lambda: is_locked(self.lock_path) and bool(self._recorded_parent_pids())),
            "launch_keep.sh should start rndis_keep.py and acquire the flock",
        )
        first_pids = self._recorded_parent_pids()
        self.extra_pids.update(first_pids)
        self.assertEqual(len(first_pids), 1)

        # Running launch_keep.sh again when legacy dir is already gone and daemon is alive
        # should still succeed without starting a second active daemon.
        res2 = subprocess.run(
            ["sh", relocated_script],
            env=self._subprocess_env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(res2.stdout.strip(), "LAUNCH-KEEP-DONE")
        time.sleep(0.3)
        self.assertEqual(self._recorded_parent_pids(), first_pids)

        # Even if a non-empty legacy directory exists, rmdir leaves it safely intact
        # and startup still succeeds using the separate .flock file.
        for pid in list(self.extra_pids):
            os.kill(pid, signal.SIGKILL)
        self.extra_pids.clear()
        self.assertTrue(wait_until(lambda: not is_locked(self.lock_path)))

        os.mkdir(legacy_dir)
        sentinel = os.path.join(legacy_dir, "keepme")
        with open(sentinel, "w", encoding="utf-8") as f:
            f.write("data")

        res3 = subprocess.run(
            ["sh", relocated_script],
            env=self._subprocess_env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertEqual(res3.stdout.strip(), "LAUNCH-KEEP-DONE")
        self.assertTrue(os.path.exists(sentinel), "Non-empty legacy directory must not be recursively deleted")
        self.assertTrue(
            wait_until(lambda: is_locked(self.lock_path) and len(self._recorded_parent_pids() - first_pids) == 1),
            "rndis_keep.py should start cleanly even when a non-empty legacy lock directory exists",
        )
        self.extra_pids.update(self._recorded_parent_pids())


if __name__ == "__main__":
    unittest.main()
