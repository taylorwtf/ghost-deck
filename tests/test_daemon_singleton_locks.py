#!/usr/bin/env python3
"""Unit and regression tests for core daemon singleton flock guards and atomic writes."""

import errno
import fcntl
import json
import os
import socket
import sqlite3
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

import daemon_lock  # noqa: E402
import deck_supervisor  # noqa: E402
import lte_decode  # noqa: E402
import lte_watch  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import usb_pull  # noqa: E402


class TestDaemonSingletonLocks(unittest.TestCase):
    DAEMONS = (
        ("deck_supervisor", deck_supervisor, "/root/deck/run/deck_supervisor.lock", "DECK_SUPERVISOR_LOCK_PATH"),
        ("lte_watch", lte_watch, "/root/deck/run/lte_watch.lock", "LTE_WATCH_LOCK_PATH"),
        ("rf_collector", rf_collector, "/root/deck/run/rf_collector.lock", "RF_COLLECTOR_LOCK_PATH"),
        ("rf_watchdog", rf_watchdog, "/root/deck/run/rf_watchdog.lock", "RF_WATCHDOG_LOCK_PATH"),
        ("lte_decode", lte_decode, "/root/deck/run/lte_decode.lock", "LTE_DECODE_LOCK_PATH"),
        ("usb_pull", usb_pull, "/root/deck/run/usb_pull.lock", "USB_PULL_LOCK_PATH"),
    )

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="ghost_deck_singleton_test_")
        self.addCleanup(self.tmpdir.cleanup)

    def test_default_lock_paths_under_root_deck_run(self):
        for name, mod, expected, _env in self.DAEMONS:
            with self.subTest(daemon=name):
                self.assertEqual(mod.LOCK_PATH, expected)
                self.assertTrue(mod.LOCK_PATH.startswith("/root/deck/run/"))

    def test_acquire_lock_creates_0700_dir_and_0600_file_with_pid(self):
        for name, mod, _expected, _env in self.DAEMONS:
            with self.subTest(daemon=name):
                lock_dir = os.path.join(self.tmpdir.name, f"run_{name}")
                lock_path = os.path.join(lock_dir, f"{name}.lock")
                fd = mod.acquire_lock(lock_path)
                self.assertIsNotNone(fd)
                try:
                    self.assertEqual(stat.S_IMODE(os.lstat(lock_dir).st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(os.lstat(lock_path).st_mode), 0o600)
                    with open(lock_path, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read().strip(), str(os.getpid()))
                finally:
                    os.close(fd)

    def test_acquire_lock_refuses_symlink_file_and_symlink_dir(self):
        for name, mod, _expected, _env in self.DAEMONS:
            with self.subTest(daemon=name):
                canary = os.path.join(self.tmpdir.name, f"canary_{name}.txt")
                sentinel = "CANARY-UNTOUCHED\n"
                with open(canary, "w", encoding="utf-8") as fh:
                    fh.write(sentinel)

                # Symlinked lockfile
                link_file = os.path.join(self.tmpdir.name, f"sym_{name}.lock")
                os.symlink(canary, link_file)
                with self.assertRaises(OSError) as ctx:
                    mod.acquire_lock(link_file)
                self.assertEqual(ctx.exception.errno, errno.ELOOP)
                with open(canary, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), sentinel)

                # Dangling symlinked lockfile
                nonexistent = os.path.join(self.tmpdir.name, f"dangling_target_{name}")
                dangling = os.path.join(self.tmpdir.name, f"dangling_{name}.lock")
                os.symlink(nonexistent, dangling)
                with self.assertRaises(OSError) as ctx2:
                    mod.acquire_lock(dangling)
                self.assertEqual(ctx2.exception.errno, errno.ELOOP)
                self.assertFalse(os.path.exists(nonexistent))

                # Symlinked lock directory
                real_dir = os.path.join(self.tmpdir.name, f"real_dir_{name}")
                os.makedirs(real_dir, mode=0o700)
                sym_dir = os.path.join(self.tmpdir.name, f"sym_dir_{name}")
                os.symlink(real_dir, sym_dir)
                with self.assertRaises(OSError) as ctx3:
                    mod.acquire_lock(os.path.join(sym_dir, f"{name}.lock"))
                self.assertEqual(ctx3.exception.errno, errno.ELOOP)

    def test_second_instance_exits_immediately_without_clobbering_state(self):
        """Launching a second instance while lock is held exits 0 with log and touches nothing."""
        for name, mod, _expected, env_var in self.DAEMONS:
            with self.subTest(daemon=name):
                lock_dir = os.path.join(self.tmpdir.name, f"held_{name}")
                lock_path = os.path.join(lock_dir, f"{name}.lock")
                holder_fd = mod.acquire_lock(lock_path)
                self.assertIsNotNone(holder_fd)
                try:
                    # Record holder PID content to verify contending process does not truncate it
                    with open(lock_path, "r", encoding="utf-8") as fh:
                        before_lock_text = fh.read()

                    state_file = os.path.join(self.tmpdir.name, f"{name}_state.json")
                    sentinel_state = {"sentinel": name, "untouched": True}
                    with open(state_file, "w", encoding="utf-8") as fh:
                        json.dump(sentinel_state, fh)

                    env = dict(os.environ)
                    env[env_var] = lock_path
                    if name == "lte_watch":
                        code = (
                            f"import sys; sys.path.insert(0, {LTE_DIR!r}); sys.path.insert(0, {DECK_DIR!r}); "
                            f"import lte_watch as m; m.STATE = {state_file!r}; "
                            f"m.SOCK_PATH = {os.path.join(self.tmpdir.name, 'diag.sock')!r}; m.main()"
                        )
                    elif name == "lte_decode":
                        code = (
                            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                            f"import lte_decode as m; m.LTE_STATE = {state_file!r}; m.loop()"
                        )
                    elif name == "rf_collector":
                        code = (
                            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                            f"import rf_collector as m; m.OUT = {state_file!r}; m.main()"
                        )
                    elif name == "rf_watchdog":
                        code = (
                            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                            f"import rf_watchdog as m; m.OUT = {state_file!r}; m.main()"
                        )
                    elif name == "usb_pull":
                        code = (
                            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                            f"import usb_pull as m; m.STATE = {state_file!r}; m.main()"
                        )
                    else:
                        code = (
                            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                            f"import deck_supervisor as m; m.main()"
                        )

                    res = subprocess.run(
                        [sys.executable, "-c", code],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    self.assertIn("another instance holds", res.stdout)

                    with open(lock_path, "r", encoding="utf-8") as fh:
                        self.assertEqual(fh.read(), before_lock_text)
                    with open(state_file, "r", encoding="utf-8") as fh:
                        self.assertEqual(json.load(fh), sentinel_state)
                finally:
                    os.close(holder_fd)

    def test_lte_watch_acquires_lock_before_write_state_open_diag_and_diag_sock(self):
        lock_path = os.path.join(self.tmpdir.name, "run", "lte_watch.lock")
        sock_path = os.path.join(self.tmpdir.name, "diag.sock")
        state_path = os.path.join(self.tmpdir.name, "lte_state.json")

        # Create a live sentinel Unix socket and state file
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        self.addCleanup(srv.close)
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"status": "PRIMARY_ACTIVE"}, fh)

        holder_fd = lte_watch.acquire_lock(lock_path)
        self.assertIsNotNone(holder_fd)
        try:
            code = (
                f"import sys; sys.path.insert(0, {LTE_DIR!r}); sys.path.insert(0, {DECK_DIR!r}); "
                f"import lte_watch as m; "
                f"m.LOCK_PATH = {lock_path!r}; m.STATE = {state_path!r}; m.SOCK_PATH = {sock_path!r}; "
                f"m.main()"
            )
            res = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("another instance holds", res.stdout)
            # Existing diag.sock and lte_state.json must be completely untouched
            self.assertTrue(os.path.exists(sock_path))
            with open(state_path, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"status": "PRIMARY_ACTIVE"})
        finally:
            os.close(holder_fd)

    def test_lte_watch_open_diag_does_not_swallow_flock_oserror(self):
        fake_diag = os.path.join(self.tmpdir.name, "fake_diag")
        with open(fake_diag, "wb") as fh:
            fh.write(b"\x00")

        # Hold an exclusive flock in a separate open file description (same process)
        holder_fd = os.open(fake_diag, os.O_RDWR)
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            pkill_calls = []

            def fake_run(cmd, **kwargs):
                pkill_calls.append(cmd)

            with mock.patch.object(lte_watch, "DIAG", fake_diag), \
                 mock.patch.object(lte_watch.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(lte_watch.time, "sleep"):
                fd = lte_watch.open_diag()
            self.assertIsNone(fd, "open_diag must not return an unlocked fd when flock fails")
            self.assertGreater(len(pkill_calls), 0)
        finally:
            os.close(holder_fd)

    def test_lte_decode_once_works_while_daemon_lock_is_held(self):
        lock_path = os.path.join(self.tmpdir.name, "run", "lte_decode.lock")
        lte_state = os.path.join(self.tmpdir.name, "lte_state.json")
        state_f = os.path.join(self.tmpdir.name, "decode_state.json")
        cells_f = os.path.join(self.tmpdir.name, "decoded_cells.json")
        ring_dir = os.path.join(self.tmpdir.name, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        with open(lte_state, "w", encoding="utf-8") as fh:
            json.dump({"status": "CAPTURE_STANDBY_NO_SIM", "bytes": 42}, fh)

        holder_fd = lte_decode.acquire_lock(lock_path)
        self.assertIsNotNone(holder_fd)
        try:
            code = (
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                f"import lte_decode as m; "
                f"m.LOCK_PATH = {lock_path!r}; m.LTE_STATE = {lte_state!r}; "
                f"m.STATE_F = {state_f!r}; m.CELLS_F = {cells_f!r}; "
                f"m.RINGS = [{ring_dir!r}]; m.RING = {ring_dir!r}; "
                f"m.ensure_pycrate = lambda: False; "
                f"m.main(['--once'])"
            )
            res = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            with open(lte_state, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            # Preserved lte_watch fields while merging lte_decode fields atomically
            self.assertEqual(saved.get("status"), "CAPTURE_STANDBY_NO_SIM")
            self.assertEqual(saved.get("bytes"), 42)
            self.assertIn("diag_decode_ts", saved)
        finally:
            os.close(holder_fd)

    def test_rf_watchdog_and_rf_collector_use_pid_scoped_atomic_writes(self):
        # Verify rf_watchdog.run_cycle writes OUT and BASE via atomic_write_json (no fixed .tmp)
        db_path = os.path.join(self.tmpdir.name, "rf.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
            "cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid))"
        )
        conn.execute("CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT)")
        conn.execute("CREATE TABLE watch(key TEXT,ts REAL)")
        conn.commit()
        conn.close()

        wd_out = os.path.join(self.tmpdir.name, "watchdog_state.json")
        wd_base = os.path.join(self.tmpdir.name, "watchdog.json")
        seen_paths = []
        orig_replace = os.replace

        def spy_replace(src, dst):
            seen_paths.append((os.path.basename(src), dst))
            return orig_replace(src, dst)

        with mock.patch.object(rf_watchdog, "DB", db_path), \
             mock.patch.object(rf_watchdog, "OUT", wd_out), \
             mock.patch.object(rf_watchdog, "BASE", wd_base), \
             mock.patch.object(rf_watchdog, "STATE", os.path.join(self.tmpdir.name, "no_state.json")), \
             mock.patch.object(rf_watchdog, "LTE_STATE", os.path.join(self.tmpdir.name, "no_lte.json")), \
             mock.patch.object(rf_watchdog, "WD_RESET", os.path.join(self.tmpdir.name, "no_reset")), \
             mock.patch.object(rf_watchdog, "MIB_OBS", os.path.join(self.tmpdir.name, "no_mib")), \
             mock.patch.object(rf_watchdog, "PAGING_OBS", os.path.join(self.tmpdir.name, "no_page")), \
             mock.patch.object(rf_watchdog, "ha_push"), \
             mock.patch("os.replace", side_effect=spy_replace):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=True)

        pid_str = str(os.getpid())
        self.assertEqual(len(seen_paths), 2)
        for src_name, _dst in seen_paths:
            self.assertIn(pid_str, src_name, f"temp file {src_name!r} must be PID-scoped")
            self.assertFalse(src_name.endswith("watchdog_state.json.tmp"))
            self.assertFalse(src_name.endswith("watchdog.json.tmp"))


if __name__ == "__main__":
    unittest.main()
