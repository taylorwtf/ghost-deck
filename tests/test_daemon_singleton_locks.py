#!/usr/bin/env python3
"""Tests for non-blocking flock singleton guards, lte_watch diag lock propagation,
lte_decode --once coexistence, and PID-scoped atomic JSON writes across core daemons.
"""

import errno
import fcntl
import json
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
LTE_DIR = os.path.join(DECK_DIR, "lte")
for _p in (DECK_DIR, LTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import deck_supervisor  # noqa: E402
import lte_decode  # noqa: E402
import lte_watch  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import usb_pull  # noqa: E402


DAEMONS = [
    ("deck_supervisor", deck_supervisor, "/root/deck/run/deck_supervisor.lock", "DECK_SUPERVISOR_LOCK_PATH", os.path.join(DECK_DIR, "deck_supervisor.py")),
    ("lte_watch", lte_watch, "/root/deck/run/lte_watch.lock", "LTE_WATCH_LOCK_PATH", os.path.join(LTE_DIR, "lte_watch.py")),
    ("rf_collector", rf_collector, "/root/deck/run/rf_collector.lock", "RF_COLLECTOR_LOCK_PATH", os.path.join(DECK_DIR, "rf_collector.py")),
    ("rf_watchdog", rf_watchdog, "/root/deck/run/rf_watchdog.lock", "RF_WATCHDOG_LOCK_PATH", os.path.join(DECK_DIR, "rf_watchdog.py")),
    ("lte_decode", lte_decode, "/root/deck/run/lte_decode.lock", "LTE_DECODE_LOCK_PATH", os.path.join(DECK_DIR, "lte_decode.py")),
    ("usb_pull", usb_pull, "/root/deck/run/usb_pull.lock", "USB_PULL_LOCK_FILE", os.path.join(DECK_DIR, "usb_pull.py")),
]


def _close_lock(lf):
    if isinstance(lf, int):
        os.close(lf)
    else:
        lf.close()


class TestDaemonSingletonLocks(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="daemon_locks_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_lock_paths_under_root_deck_run(self):
        for name, mod, expected_path, _, _ in DAEMONS:
            with self.subTest(daemon=name):
                self.assertEqual(mod.LOCK_PATH, expected_path)

    def test_acquire_lock_permissions_contention_and_symlink_refusal(self):
        for name, mod, _, _, _ in DAEMONS:
            with self.subTest(daemon=name):
                case_dir = os.path.join(self.tmpdir, name)
                run_dir = os.path.join(case_dir, "run")
                lock_path = os.path.join(run_dir, f"{name}.lock")

                # Acquiring lock creates 0700 dir and 0600 file and writes PID
                lf = mod.acquire_lock(lock_path)
                self.assertIsNotNone(lf)
                try:
                    self.assertEqual(stat.S_IMODE(os.lstat(run_dir).st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(os.lstat(lock_path).st_mode), 0o600)
                    with open(lock_path, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read().strip(), str(os.getpid()))

                    # Second non-blocking acquisition returns None without clobbering PID
                    self.assertIsNone(mod.acquire_lock(lock_path))
                    with open(lock_path, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read().strip(), str(os.getpid()))
                finally:
                    _close_lock(lf)

                # Symlinked lockfile fails closed with ELOOP without clobbering canary
                canary = os.path.join(case_dir, "canary.txt")
                sentinel = "CANARY-DO-NOT-CLOBBER\n"
                with open(canary, "w", encoding="utf-8") as fh:
                    fh.write(sentinel)
                sym_lock = os.path.join(run_dir, "sym.lock")
                os.symlink(canary, sym_lock)
                with self.assertRaises(OSError) as ctx:
                    mod.acquire_lock(sym_lock)
                self.assertEqual(ctx.exception.errno, errno.ELOOP)
                with open(canary, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel)

                # Symlinked lock directory fails closed with ELOOP
                real_dir = os.path.join(case_dir, "real_dir")
                os.makedirs(real_dir, mode=0o700)
                sym_dir = os.path.join(case_dir, "sym_dir")
                os.symlink(real_dir, sym_dir)
                with self.assertRaises(OSError) as ctx:
                    mod.acquire_lock(os.path.join(sym_dir, f"{name}.lock"))
                self.assertEqual(ctx.exception.errno, errno.ELOOP)

    def test_duplicate_subprocess_exits_cleanly_on_contention(self):
        for name, mod, _, env_var, script_path in DAEMONS:
            with self.subTest(daemon=name):
                lock_path = os.path.join(self.tmpdir, f"{name}_sub", "run", f"{name}.lock")
                lf = mod.acquire_lock(lock_path)
                self.assertIsNotNone(lf)
                try:
                    env = os.environ.copy()
                    env[env_var] = lock_path
                    res = subprocess.run(
                        [sys.executable, script_path],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(
                        res.returncode,
                        0,
                        f"{name} exited {res.returncode} on contention: stdout={res.stdout!r} stderr={res.stderr!r}",
                    )
                    combined = res.stdout + res.stderr
                    self.assertIn("another instance holds", combined)
                finally:
                    _close_lock(lf)

    def test_lte_watch_acquires_lock_before_write_state_open_diag_or_bridge(self):
        lock_path = os.path.join(self.tmpdir, "lte_order", "run", "lte_watch.lock")
        lf = lte_watch.acquire_lock(lock_path)
        self.assertIsNotNone(lf)
        try:
            with mock.patch.object(lte_watch, "LOCK_PATH", lock_path), \
                 mock.patch.object(lte_watch, "write_state") as m_write, \
                 mock.patch.object(lte_watch, "open_diag") as m_open, \
                 mock.patch.object(lte_watch, "DiagBridge") as m_bridge, \
                 mock.patch.object(lte_watch.os, "makedirs") as m_makedirs:
                with self.assertRaises(SystemExit) as ctx:
                    lte_watch.main()
                self.assertEqual(ctx.exception.code, 0)
                self.assertEqual(m_write.call_count, 0)
                self.assertEqual(m_open.call_count, 0)
                self.assertEqual(m_bridge.call_count, 0)
                for call in m_makedirs.call_args_list:
                    self.assertNotEqual(call.args[0], lte_watch.RING)
        finally:
            _close_lock(lf)

    def test_lte_watch_open_diag_does_not_swallow_flock_oserror(self):
        diag_path = os.path.join(self.tmpdir, "fake_diag")
        with open(diag_path, "wb") as fh:
            fh.write(b"")

        # Hold an exclusive flock on fake_diag so open_diag()'s flock raises EAGAIN/EWOULDBLOCK
        holder_fd = os.open(diag_path, os.O_RDWR)
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            attempts = []

            def _stop_after_one_sleep(_sec):
                attempts.append("slept")
                raise RuntimeError("stop-retry-loop")

            with mock.patch.object(lte_watch, "DIAG", diag_path), \
                 mock.patch.object(lte_watch.time, "sleep", side_effect=_stop_after_one_sleep):
                with self.assertRaises(RuntimeError) as ctx:
                    lte_watch.open_diag()
                self.assertEqual(str(ctx.exception), "stop-retry-loop")
                self.assertEqual(attempts, ["slept"])
        finally:
            os.close(holder_fd)

    def test_lte_decode_once_coexists_with_daemon_lock(self):
        lock_path = os.path.join(self.tmpdir, "lte_dec", "run", "lte_decode.lock")
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, mode=0o700)
        lte_state = os.path.join(self.tmpdir, "lte_state.json")
        dec_state = os.path.join(self.tmpdir, "decode_state.json")
        mib_obs = os.path.join(self.tmpdir, "mib_obs.json")
        paging_obs = os.path.join(self.tmpdir, "paging_obs.json")
        db_path = os.path.join(self.tmpdir, "rf.db")

        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump({"status": "LIVE"}, fh)

        # Hold the long-running daemon lock
        lf = lte_decode.acquire_lock(lock_path)
        self.assertIsNotNone(lf)
        try:
            cells_f = os.path.join(self.tmpdir, "decoded_cells.json")
            with mock.patch.object(lte_decode, "LOCK_PATH", lock_path), \
                 mock.patch.object(lte_decode, "RING", ring_dir), \
                 mock.patch.object(lte_decode, "LTE_STATE", lte_state), \
                 mock.patch.object(lte_decode, "STATE_F", dec_state), \
                 mock.patch.object(lte_decode, "CELLS_F", cells_f), \
                 mock.patch.object(lte_decode, "MIB_F", mib_obs), \
                 mock.patch.object(lte_decode, "PAGE_F", paging_obs), \
                 mock.patch.object(lte_decode, "RFDB", db_path):
                # --once runs decode_once() without failing on the daemon singleton lock
                out = lte_decode.decode_once()
                self.assertIsInstance(out, dict)
            # lte_state.json remains valid JSON
            with open(lte_state, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.assertEqual(loaded.get("status"), "LIVE")
        finally:
            _close_lock(lf)

    def test_rf_collector_and_rf_watchdog_use_atomic_write_json(self):
        with open(os.path.join(DECK_DIR, "rf_collector.py"), "r", encoding="utf-8") as fh:
            collector_src = fh.read()
        with open(os.path.join(DECK_DIR, "rf_watchdog.py"), "r", encoding="utf-8") as fh:
            watchdog_src = fh.read()

        self.assertIn("atomic_write_json(OUT, st)", collector_src)
        self.assertNotIn('OUT + ".tmp"', collector_src)
        self.assertIn("atomic_write_json(BASE, next_base)", watchdog_src)
        self.assertIn("atomic_write_json(\n        OUT,", watchdog_src)
        self.assertNotIn('OUT + ".tmp"', watchdog_src)
        self.assertNotIn('BASE + ".tmp"', watchdog_src)


if __name__ == "__main__":
    unittest.main()
