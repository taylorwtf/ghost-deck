#!/usr/bin/env python3
"""Unit and regression tests for daemon lockfile handling (CWE-59)."""

import errno
import fcntl
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import sensor_daemon  # noqa: E402
import talk_ptt  # noqa: E402


class TestLoggerLockfiles(unittest.TestCase):
    MODULES = (
        ("gnss_log", gnss_log, "/root/deck/gnss_log.lock"),
        ("modem_log", modem_log, "/root/deck/modem_log.lock"),
        ("talk_ptt", talk_ptt, "/root/deck/talk_ptt.lock"),
        ("sensor_daemon", sensor_daemon, "/root/deck/sensor_daemon.lock"),
    )

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lock_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_lock_paths_under_root_deck(self):
        for name, mod, expected in self.MODULES:
            with self.subTest(module=name):
                self.assertEqual(mod.LOCK, expected)
                self.assertTrue(mod.LOCK.startswith("/root/deck/"))
                self.assertFalse(mod.LOCK.startswith("/tmp/"))

    def test_acquire_lock_creates_0600_file_and_writes_pid(self):
        for name, mod, _ in self.MODULES:
            with self.subTest(module=name):
                lock_path = os.path.join(self.tmpdir, f"{name}.lock")
                lf = mod.acquire_lock(lock_path)
                self.assertIsNotNone(lf)
                try:
                    mode = stat.S_IMODE(os.lstat(lock_path).st_mode)
                    self.assertEqual(mode, 0o600)
                    with open(lock_path, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read().strip(), str(os.getpid()))
                finally:
                    lf.close()

    def test_acquire_lock_refuses_symlink_with_eloop_and_preserves_target(self):
        for name, mod, _ in self.MODULES:
            with self.subTest(module=name):
                canary = os.path.join(self.tmpdir, f"{name}_canary.txt")
                sentinel = "CANARY-DO-NOT-CLOBBER\n"
                with open(canary, "w", encoding="utf-8") as fh:
                    fh.write(sentinel)

                lock_link = os.path.join(self.tmpdir, f"{name}.lock")
                os.symlink(canary, lock_link)

                with self.assertRaises(OSError) as ctx:
                    mod.acquire_lock(lock_link)
                self.assertEqual(ctx.exception.errno, errno.ELOOP)

                with open(canary, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel)

    def test_acquire_lock_refuses_dangling_symlink_with_eloop(self):
        for name, mod, _ in self.MODULES:
            with self.subTest(module=name):
                nonexistent = os.path.join(self.tmpdir, f"{name}_nonexistent.txt")
                lock_link = os.path.join(self.tmpdir, f"{name}_dangling.lock")
                os.symlink(nonexistent, lock_link)

                with self.assertRaises(OSError) as ctx:
                    mod.acquire_lock(lock_link)
                self.assertEqual(ctx.exception.errno, errno.ELOOP)
                self.assertFalse(os.path.exists(nonexistent))

    def test_acquire_lock_missing_parent_dir_raises_enoent(self):
        for name, mod, _ in self.MODULES:
            with self.subTest(module=name):
                missing_lock = os.path.join(self.tmpdir, "does_not_exist", f"{name}.lock")
                with self.assertRaises(OSError) as ctx:
                    mod.acquire_lock(missing_lock)
                self.assertEqual(ctx.exception.errno, errno.ENOENT)

    def test_held_lock_does_not_truncate_target_file(self):
        for name, mod, _ in self.MODULES:
            with self.subTest(module=name):
                lock_path = os.path.join(self.tmpdir, f"{name}_held.lock")
                holder_payload = "999999"
                holder = open(lock_path, "w+", encoding="utf-8")
                try:
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    holder.write(holder_payload)
                    holder.flush()

                    # Contention in a separate process must exit 0 without truncating.
                    code = (
                        f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                        f"import {name} as m; m.LOCK = {lock_path!r}; m.main()"
                    )
                    res = subprocess.run(
                        [sys.executable, "-c", code],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    self.assertIn("another instance holds", res.stdout)

                    holder.seek(0)
                    self.assertEqual(holder.read(), holder_payload)
                finally:
                    holder.close()

    def test_main_exits_nonzero_on_symlink_lock(self):
        for name, _, _ in self.MODULES:
            with self.subTest(module=name):
                canary = os.path.join(self.tmpdir, f"{name}_main_canary.txt")
                sentinel = "MAIN-CANARY-INTACT\n"
                with open(canary, "w", encoding="utf-8") as fh:
                    fh.write(sentinel)

                lock_link = os.path.join(self.tmpdir, f"{name}_main.lock")
                os.symlink(canary, lock_link)

                code = (
                    f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                    f"import {name} as m; m.LOCK = {lock_link!r}; m.main()"
                )
                res = subprocess.run(
                    [sys.executable, "-c", code],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("failed to open lockfile", res.stderr)

                with open(canary, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel)

    def test_tmp_lockfile_symlinks_are_ignored_on_startup(self):
        """Symlinked lockfiles must be refused, never followed (canary check).

        Runs via import + patched LOCK (not by launching the daemon scripts
        directly: they enter an infinite loop and a live instance may hold
        the real /root/deck/*.lock paths).
        """
        sentinel = "UNTOUCHED-CANARY\n"
        for name, _, _ in self.MODULES:
            canary = os.path.join(self.tmpdir, f"canary_{name}.txt")
            with open(canary, "w", encoding="utf-8") as fh:
                fh.write(sentinel)
            lock_link = os.path.join(self.tmpdir, f"{name}_main.lock")
            os.symlink(canary, lock_link)
            code = (
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                f"import {name} as m; m.LOCK = {lock_link!r}; m.main()"
            )
            res = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("failed to open lockfile", res.stderr)
            with open(canary, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), sentinel)

    def test_acquire_lock_closes_fd_when_fdopen_fails(self):
        for name, mod, _ in self.MODULES:
            with self.subTest(module=name):
                lock_path = os.path.join(self.tmpdir, f"{name}_fdopen_fail.lock")
                with mock.patch.object(os, "fdopen", side_effect=OSError("fdopen failed")):
                    with mock.patch.object(os, "close", wraps=os.close) as mock_close:
                        with self.assertRaises(OSError):
                            mod.acquire_lock(lock_path)
                        self.assertEqual(mock_close.call_count, 1)


class TestTalkPttAlsaLock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_alsa_lock_test_")
        self._orig_alsa_lock = talk_ptt.ALSA_LOCK
        talk_ptt._release_alsa_lock()

    def tearDown(self):
        talk_ptt._release_alsa_lock()
        talk_ptt.ALSA_LOCK = self._orig_alsa_lock
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_alsa_lock_creates_0600_file_and_holds_exclusive_flock(self):
        alsa_lock = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_ptt.ALSA_LOCK = alsa_lock

        talk_ptt._acquire_alsa_lock()
        try:
            mode = stat.S_IMODE(os.lstat(alsa_lock).st_mode)
            self.assertEqual(mode, 0o600)
            with open(alsa_lock, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), f"talk_ptt:{os.getpid()}")

            # Verify exclusive flock is held without truncating.
            probe = open(alsa_lock, "r+", encoding="utf-8")
            try:
                with self.assertRaises(OSError) as ctx:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIn(ctx.exception.errno, (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES))
            finally:
                probe.close()
        finally:
            talk_ptt._release_alsa_lock()

    def test_alsa_lock_refuses_symlink_with_eloop_and_preserves_target(self):
        canary = os.path.join(self.tmpdir, "alsa_canary.txt")
        sentinel = "ALSA-CANARY-INTACT\n"
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write(sentinel)

        lock_link = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        os.symlink(canary, lock_link)
        talk_ptt.ALSA_LOCK = lock_link

        with self.assertRaises(OSError) as ctx:
            talk_ptt._acquire_alsa_lock()
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertIsNone(talk_ptt.alsa_lock_fh)

        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), sentinel)

    def test_alsa_lock_refuses_dangling_symlink_with_eloop(self):
        nonexistent = os.path.join(self.tmpdir, "alsa_nonexistent.txt")
        lock_link = os.path.join(self.tmpdir, "alsa_dangling.lock")
        os.symlink(nonexistent, lock_link)
        talk_ptt.ALSA_LOCK = lock_link

        with self.assertRaises(OSError) as ctx:
            talk_ptt._acquire_alsa_lock()
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertFalse(os.path.exists(nonexistent))

    def test_alsa_lock_contention_does_not_signal_unverified_holder_and_times_out_cleanly(self):
        alsa_lock = os.path.join(self.tmpdir, "alsa_contended.lock")
        alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        orig_alerts = talk_ptt.ALERTS
        talk_ptt.ALSA_LOCK = alsa_lock
        talk_ptt.ALERTS = alerts_path

        holder = open(alsa_lock, "w+", encoding="utf-8")
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder.write("unknown_tool:999999\n")
            holder.flush()

            with mock.patch.object(talk_ptt.os, "kill") as mock_kill:
                acquired = talk_ptt._acquire_alsa_lock(timeout=0.06, poll_interval=0.01)

            self.assertFalse(acquired)
            self.assertIsNone(talk_ptt.alsa_lock_fh)
            mock_kill.assert_not_called()

            with open(alerts_path, "r", encoding="utf-8") as fh:
                line = fh.readline()
            self.assertIn("alsa lock busy", line)
            self.assertIn("owner=unknown_tool", line)
        finally:
            holder.close()
            talk_ptt.ALERTS = orig_alerts

    def test_alsa_lock_preempt_sends_sigterm_at_most_once_and_ignores_signal_errors(self):
        import signal as _signal

        alsa_lock = os.path.join(self.tmpdir, "alsa_preempt_err.lock")
        alerts_path = os.path.join(self.tmpdir, "alerts_err.jsonl")
        orig_alerts = talk_ptt.ALERTS
        talk_ptt.ALSA_LOCK = alsa_lock
        talk_ptt.ALERTS = alerts_path

        holder = open(alsa_lock, "w+", encoding="utf-8")
        try:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder.write("acoustic_probe:43210\n")
            holder.flush()

            for err_cls in (ProcessLookupError, PermissionError):
                with self.subTest(err_cls=err_cls.__name__):
                    with (
                        mock.patch.object(talk_ptt, "_is_preemptible_lab_probe", return_value=True),
                        mock.patch.object(talk_ptt.os, "kill", side_effect=err_cls()) as mock_kill,
                    ):
                        acquired = talk_ptt._acquire_alsa_lock(timeout=0.05, poll_interval=0.01)

                    self.assertFalse(acquired)
                    self.assertIsNone(talk_ptt.alsa_lock_fh)
                    mock_kill.assert_called_once_with(43210, _signal.SIGTERM)
        finally:
            holder.close()
            talk_ptt.ALERTS = orig_alerts


if __name__ == "__main__":
    unittest.main()
