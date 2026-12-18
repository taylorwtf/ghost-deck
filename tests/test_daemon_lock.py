#!/usr/bin/env python3
"""Tests for shared daemon lock helper and single-instance locking across all eleven core daemons."""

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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import daemon_lock  # noqa: E402


ALL_DAEMONS = [
    ("deck_server", os.path.join(DECK_DIR, "deck_server.py"), []),
    ("rf_collector", os.path.join(DECK_DIR, "rf_collector.py"), []),
    ("rf_watchdog", os.path.join(DECK_DIR, "rf_watchdog.py"), []),
    ("lte_decode", os.path.join(DECK_DIR, "lte_decode.py"), []),
    ("lte_decode", os.path.join(DECK_DIR, "lte_decode.py"), ["--once"]),
    ("usb_pull", os.path.join(DECK_DIR, "usb_pull.py"), []),
    ("rndis_keep", os.path.join(DECK_DIR, "rndis_keep.py"), []),
    ("modem_log", os.path.join(DECK_DIR, "modem_log.py"), []),
    ("gnss_log", os.path.join(DECK_DIR, "gnss_log.py"), []),
    ("talk_ptt", os.path.join(DECK_DIR, "talk_ptt.py"), []),
    ("sensor_daemon", os.path.join(DECK_DIR, "sensor_daemon.py"), []),
    ("lte_watch", os.path.join(DECK_DIR, "lte", "lte_watch.py"), []),
]


class TestDaemonLock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lock_test_")
        self.lock_dir = os.path.join(self.tmpdir, "run")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_acquire_creates_0700_dir_0600_file_and_writes_pid(self):
        fh = daemon_lock.acquire_daemon_lock("sample_daemon", lock_dir=self.lock_dir)
        try:
            lock_path = os.path.join(self.lock_dir, "sample_daemon.lock")
            self.assertTrue(os.path.isdir(self.lock_dir))
            self.assertTrue(os.path.isfile(lock_path))
            self.assertEqual(stat.S_IMODE(os.stat(self.lock_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)
            with open(lock_path, "r", encoding="ascii") as rf:
                content = rf.read()
            self.assertEqual(content, f"{os.getpid()}\n")
        finally:
            fh.close()

    def test_invalid_lock_name_rejected(self):
        for bad in ("", ".", "..", "a/b", "../escape"):
            with self.assertRaises(ValueError):
                daemon_lock.acquire_daemon_lock(bad, lock_dir=self.lock_dir)

    def test_symlink_lockfile_rejected_by_o_nofollow(self):
        os.makedirs(self.lock_dir, mode=0o700, exist_ok=True)
        victim = os.path.join(self.tmpdir, "victim.txt")
        with open(victim, "w", encoding="ascii") as f:
            f.write("DO-NOT-TOUCH\n")
        sym_lock = os.path.join(self.lock_dir, "sym_daemon.lock")
        os.symlink(victim, sym_lock)

        with self.assertRaises(OSError):
            daemon_lock.acquire_daemon_lock("sym_daemon", lock_dir=self.lock_dir)

        with open(victim, "r", encoding="ascii") as f:
            self.assertEqual(f.read(), "DO-NOT-TOUCH\n")

    def test_duplicate_contention_exits_zero_and_preserves_pid_file(self):
        fh = daemon_lock.acquire_daemon_lock("dup_test", lock_dir=self.lock_dir)
        lock_path = os.path.join(self.lock_dir, "dup_test.lock")
        expected_pid_text = f"{os.getpid()}\n"
        orig_ino = os.stat(lock_path).st_ino
        try:
            env = dict(os.environ)
            env["DECK_LOCK_DIR"] = self.lock_dir
            code = (
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                "from daemon_lock import acquire_daemon_lock; "
                "acquire_daemon_lock('dup_test'); "
                "print('SHOULD_NOT_REACH')"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(lock_path, proc.stdout)
            self.assertNotIn("SHOULD_NOT_REACH", proc.stdout)

            # Active holder's PID file must remain intact and non-empty on the same inode.
            self.assertEqual(os.stat(lock_path).st_ino, orig_ino)
            with open(lock_path, "r", encoding="ascii") as rf:
                self.assertEqual(rf.read(), expected_pid_text)
        finally:
            fh.close()

    def test_automatic_lock_release_after_child_crash(self):
        env = dict(os.environ)
        env["DECK_LOCK_DIR"] = self.lock_dir
        lock_path = os.path.join(self.lock_dir, "crash_test.lock")

        holder_code = (
            f"import sys, time; sys.path.insert(0, {DECK_DIR!r}); "
            "from daemon_lock import acquire_daemon_lock; "
            "fh = acquire_daemon_lock('crash_test'); "
            "print('LOCKED', flush=True); "
            "time.sleep(60)"
        )
        child1 = subprocess.Popen(
            [sys.executable, "-u", "-c", holder_code],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = child1.stdout.readline().strip()
            self.assertEqual(line, "LOCKED")
            orig_ino = os.stat(lock_path).st_ino
            with open(lock_path, "r", encoding="ascii") as rf:
                self.assertEqual(rf.read(), f"{child1.pid}\n")

            # Simulate an ungraceful crash with SIGKILL.
            os.kill(child1.pid, signal.SIGKILL)
            child1.wait(timeout=5)
        finally:
            if child1.poll() is None:
                child1.kill()
                child1.wait(timeout=5)
            child1.stdout.close()
            child1.stderr.close()

        # Lockfile must still exist (never unlinked), and replacement process can immediately acquire it.
        self.assertTrue(os.path.exists(lock_path))
        self.assertEqual(os.stat(lock_path).st_ino, orig_ino)

        reacquire_code = (
            f"import os, sys; sys.path.insert(0, {DECK_DIR!r}); "
            "from daemon_lock import acquire_daemon_lock; "
            "fh = acquire_daemon_lock('crash_test'); "
            "print(os.getpid(), flush=True); "
            "fh.close()"
        )
        proc2 = subprocess.run(
            [sys.executable, "-c", reacquire_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        child2_pid = proc2.stdout.strip()
        self.assertTrue(child2_pid.isdigit())
        self.assertNotEqual(int(child2_pid), child1.pid)
        self.assertEqual(os.stat(lock_path).st_ino, orig_ino)
        with open(lock_path, "r", encoding="ascii") as rf:
            self.assertEqual(rf.read(), f"{child2_pid}\n")

    def test_import_safety_for_deck_server_and_lte_decode(self):
        env = dict(os.environ)
        env["DECK_LOCK_DIR"] = self.lock_dir
        for mod in ("deck_server", "lte_decode"):
            code = f"import sys; sys.path.insert(0, {DECK_DIR!r}); import {mod}; print('OK')"
            proc = subprocess.run(
                [sys.executable, "-c", code],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f"import {mod} failed: {proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "OK")
        self.assertFalse(os.path.exists(self.lock_dir))

    def test_lte_watch_open_diag_does_not_swallow_eagain(self):
        lte_dir = os.path.join(DECK_DIR, "lte")
        if lte_dir not in sys.path:
            sys.path.insert(0, lte_dir)
        import lte_watch  # noqa: E402

        fake_diag = os.path.join(self.tmpdir, "fake_diag")
        with open(fake_diag, "wb") as f:
            f.write(b"\x00")

        # Hold an exclusive flock on fake_diag from a child process so open_diag hits EAGAIN/EWOULDBLOCK.
        holder_code = (
            f"import fcntl, os, time; "
            f"fd = os.open({fake_diag!r}, os.O_RDWR); "
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
            "print('HELD', flush=True); "
            "time.sleep(30)"
        )
        holder = subprocess.Popen(
            [sys.executable, "-u", "-c", holder_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        orig_diag = lte_watch.DIAG
        try:
            self.assertEqual(holder.stdout.readline().strip(), "HELD")
            lte_watch.DIAG = fake_diag
            t0 = time.monotonic()
            fd = lte_watch.open_diag()
            elapsed = time.monotonic() - t0
            self.assertIsNone(fd)
            # Must return immediately on contention instead of sleeping through 40 retries.
            self.assertLess(elapsed, 2.0)
        finally:
            lte_watch.DIAG = orig_diag
            holder.kill()
            holder.wait(timeout=5)
            holder.stdout.close()
            holder.stderr.close()

    def test_all_eleven_daemons_exit_cleanly_on_duplicate_launch(self):
        env = dict(os.environ)
        env["DECK_LOCK_DIR"] = self.lock_dir
        env["DECK_AUTH_TOKEN"] = "test-daemon-lock-token"
        env["DECK_PORT"] = "0"

        for lock_name, script_path, extra_args in ALL_DAEMONS:
            with self.subTest(daemon=lock_name, args=extra_args):
                fh = daemon_lock.acquire_daemon_lock(lock_name, lock_dir=self.lock_dir)
                lock_path = os.path.join(self.lock_dir, f"{lock_name}.lock")
                expected_pid = f"{os.getpid()}\n"
                try:
                    proc = subprocess.run(
                        [sys.executable, "-u", script_path] + extra_args,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"{script_path} {extra_args} failed: stdout={proc.stdout!r} stderr={proc.stderr!r}",
                    )
                    self.assertIn(lock_path, proc.stdout)
                    with open(lock_path, "r", encoding="ascii") as rf:
                        self.assertEqual(rf.read(), expected_pid)
                finally:
                    fh.close()

    def test_launch_keep_has_no_mkdir_lock(self):
        launch_keep = os.path.join(DECK_DIR, "launch_keep.sh")
        with open(launch_keep, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn("mkdir /tmp/rndis_keep.lock", content)
        self.assertIn("rndis_keep.py", content)


if __name__ == "__main__":
    unittest.main()
