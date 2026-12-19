#!/usr/bin/env python3
"""Unit and regression tests for gnss_log and modem_log lockfile handling (CWE-59)."""

import errno
import fcntl
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import gnss_log  # noqa: E402
import modem_log  # noqa: E402


class TestLoggerLockfiles(unittest.TestCase):
    MODULES = (
        ("gnss_log", gnss_log, "/root/deck/gnss_log.lock"),
        ("modem_log", modem_log, "/root/deck/modem_log.lock"),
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
        """Regression test matching the task spec canary check."""
        canary_gnss = os.path.join(self.tmpdir, "canary_gnss.txt")
        canary_modem = os.path.join(self.tmpdir, "canary_modem.txt")
        sentinel = "UNTOUCHED-CANARY\n"
        for p in (canary_gnss, canary_modem):
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(sentinel)

        tmp_gnss = "/tmp/gnss_log.lock"
        tmp_modem = "/tmp/modem_log.lock"
        created = []
        try:
            for link_path, target in ((tmp_gnss, canary_gnss), (tmp_modem, canary_modem)):
                if os.path.lexists(link_path):
                    os.unlink(link_path)
                os.symlink(target, link_path)
                created.append(link_path)

            env = os.environ.copy()
            env["PYTHONPATH"] = DECK_DIR
            for script in (
                os.path.join(DECK_DIR, "gnss_log.py"),
                os.path.join(DECK_DIR, "modem_log.py"),
            ):
                subprocess.run(
                    [sys.executable, script],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )

            for p in (canary_gnss, canary_modem):
                with open(p, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel)
        finally:
            for link_path in created:
                if os.path.islink(link_path):
                    os.unlink(link_path)


if __name__ == "__main__":
    unittest.main()
