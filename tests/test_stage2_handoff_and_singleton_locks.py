#!/usr/bin/env python3
"""Unit and regression tests for Stage 2 handoff, sole supervisor ownership,
shared singleton flock lockfiles, lte_watch lock-before-unlink, and atomic JSON writes.
"""

import errno
import fcntl
import json
import os
import shutil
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

import deck_supervisor  # noqa: E402
import lte_decode  # noqa: E402
import lte_watch  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import state_io  # noqa: E402
import usb_pull  # noqa: E402


def _make_script(path, mode=0o700, content="#!/usr/bin/env python3\n"):
    parent = os.path.dirname(path)
    if not os.path.exists(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, mode)


class TestStage2HandoffAndOwnership(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.run_dir = os.path.join(self.deck, "run")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.boot_id_path = os.path.join(self.tmpdir.name, "boot_id")
        self.ready_path = os.path.join(self.run_dir, "stage2.ready")
        os.makedirs(self.log_dir, mode=0o700)
        os.makedirs(self.run_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.chmod(self.run_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)
        with open(self.boot_id_path, "w", encoding="utf-8") as fh:
            fh.write("boot-uuid-current\n")

        self.core_paths = [
            os.path.join(self.deck, rel) for rel in deck_supervisor.CORE_DAEMON_REL
        ]
        for path in self.core_paths:
            _make_script(path, 0o700)

    def _run_cycle(self, handoff_state, refusal_state, now_mono, timeout=45.0, shed_state=None):
        spawned = []
        android_cmds = []

        def fake_popen(cmd, **kwargs):
            spawned.append(list(cmd))
            proc = mock.MagicMock()
            proc.pid = 2000 + len(spawned)
            return proc

        def fake_android(cmd, **kwargs):
            android_cmds.append(list(cmd))
            return True, 0, ""

        with mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(deck_supervisor, "_run_android_cmd", side_effect=fake_android), \
             mock.patch.object(deck_supervisor, "evict_hq_ftm", return_value=True) as m_evict:
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy_ble.sh"),
                refusal_state=refusal_state,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                enable_sensor_daemon=False,
                shed_state=shed_state if shed_state is not None else {"shed_ui": False, "shed_daemons": False},
                stage2_ready_path=self.ready_path,
                stage2_handoff_timeout=timeout,
                handoff_state=handoff_state,
                wait_for_stage2=True,
                boot_id_path=self.boot_id_path,
                now_mono=now_mono,
            )
        return spawned, android_cmds, m_evict

    def test_stage2_handoff_defers_lte_usb_and_kiosk_until_marker_present(self):
        handoff_state = {"started_mono": None, "released": False, "source": None}
        refusal_state = {}

        # Cycle 1: no stage2.ready marker -> deck_server starts immediately;
        # lte_watch, usb_pull, and kiosk are deferred.
        spawned1, android1, evict1 = self._run_cycle(handoff_state, refusal_state, now_mono=100.0)
        launched_scripts_1 = {cmd[2] for cmd in spawned1 if len(cmd) >= 3}

        self.assertIn(os.path.join(self.deck, "deck_server.py"), launched_scripts_1)
        self.assertNotIn(os.path.join(self.deck, "lte/lte_watch.py"), launched_scripts_1)
        self.assertNotIn(os.path.join(self.deck, "usb_pull.py"), launched_scripts_1)
        self.assertEqual(android1, [])
        self.assertFalse(handoff_state["released"])
        evict1.assert_not_called()

        # Stale marker from previous boot must be rejected.
        with open(self.ready_path, "w", encoding="utf-8") as fh:
            fh.write("ready=1\nboot_id=boot-uuid-previous\n")
        os.chmod(self.ready_path, 0o600)
        spawned_stale, android_stale, evict_stale = self._run_cycle(
            handoff_state, refusal_state, now_mono=105.0
        )
        launched_stale = {cmd[2] for cmd in spawned_stale if len(cmd) >= 3}
        self.assertNotIn(os.path.join(self.deck, "lte/lte_watch.py"), launched_stale)
        self.assertNotIn(os.path.join(self.deck, "usb_pull.py"), launched_stale)
        self.assertEqual(android_stale, [])
        self.assertFalse(handoff_state["released"])
        evict_stale.assert_not_called()

        # Valid marker for current boot releases deferred daemons + kiosk without fallback eviction.
        with open(self.ready_path, "w", encoding="utf-8") as fh:
            fh.write("ready=1\nboot_id=boot-uuid-current\nhq_ftm_evicted=1\nusb_pull_auth_ok=1\n")
        os.chmod(self.ready_path, 0o600)
        spawned2, android2, evict2 = self._run_cycle(handoff_state, refusal_state, now_mono=108.0)
        launched_scripts_2 = {cmd[2] for cmd in spawned2 if len(cmd) >= 3}

        self.assertIn(os.path.join(self.deck, "lte/lte_watch.py"), launched_scripts_2)
        self.assertIn(os.path.join(self.deck, "usb_pull.py"), launched_scripts_2)
        self.assertEqual(
            android2,
            [[deck_supervisor.AM_BIN, "start", "-n", deck_supervisor.KIOSK_ACTIVITY]],
        )
        self.assertTrue(handoff_state["released"])
        self.assertEqual(handoff_state["source"], "marker")
        evict2.assert_not_called()

    def test_stage2_handoff_timeout_runs_fallback_hq_ftm_eviction_and_releases(self):
        handoff_state = {"started_mono": None, "released": False, "source": None}
        refusal_state = {}

        # Before timeout: deferred
        spawned1, android1, evict1 = self._run_cycle(
            handoff_state, refusal_state, now_mono=500.0, timeout=30.0
        )
        self.assertFalse(handoff_state["released"])
        self.assertEqual(android1, [])
        evict1.assert_not_called()

        # At timeout: logs warning, evicts hq_ftm, launches lte_watch, usb_pull, and kiosk
        spawned2, android2, evict2 = self._run_cycle(
            handoff_state, refusal_state, now_mono=530.5, timeout=30.0
        )
        launched_scripts_2 = {cmd[2] for cmd in spawned2 if len(cmd) >= 3}
        self.assertTrue(handoff_state["released"])
        self.assertEqual(handoff_state["source"], "timeout")
        evict2.assert_called_once()
        self.assertIn(os.path.join(self.deck, "lte/lte_watch.py"), launched_scripts_2)
        self.assertIn(os.path.join(self.deck, "usb_pull.py"), launched_scripts_2)
        self.assertEqual(
            android2,
            [[deck_supervisor.AM_BIN, "start", "-n", deck_supervisor.KIOSK_ACTIVITY]],
        )
        with open(self.log_path, "r", encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertIn("stage2 handoff timed out", log_text)
        self.assertIn("fallback hq_ftm eviction", log_text)

    def test_stage2_ready_marker_rejects_symlink(self):
        decoy = os.path.join(self.tmpdir.name, "decoy_ready")
        with open(decoy, "w", encoding="utf-8") as fh:
            fh.write("ready=1\nboot_id=boot-uuid-current\n")
        os.chmod(decoy, 0o600)
        os.symlink(decoy, self.ready_path)

        ok, err = deck_supervisor.check_stage2_ready(
            ready_path=self.ready_path,
            expected_uid=self.uid,
            boot_id_path=self.boot_id_path,
        )
        self.assertFalse(ok)
        self.assertIn("symlink", err)

    def test_stage2_service_script_removes_duplicate_launches_and_kiosk(self):
        with open(os.path.join(REPO_ROOT, "boot", "stage2-service.sh"), "r", encoding="utf-8") as fh:
            content = fh.read()
        for target in ("lte_watch", "rf_collector", "rf_watchdog", "usb_pull", "lte_decode"):
            self.assertNotIn(f'_s2_launch_py "{target}"', content)
        self.assertNotIn("am start -n com.local.deckkiosk", content)
        self.assertIn("pkill -f hq_ftm", content)
        self.assertIn("_s2_write_handoff_marker", content)
        self.assertIn("launch_keep.sh", content)


class TestSingletonLocksAndContention(unittest.TestCase):
    MODULES = (
        ("deck_supervisor", deck_supervisor, "/root/deck/run/deck_supervisor.lock", "DECK_SUPERVISOR_LOCK_FILE"),
        ("lte_watch", lte_watch, "/root/deck/run/lte_watch.lock", "LTE_WATCH_LOCK_FILE"),
        ("rf_collector", rf_collector, "/root/deck/run/rf_collector.lock", "RF_COLLECTOR_LOCK_FILE"),
        ("rf_watchdog", rf_watchdog, "/root/deck/run/rf_watchdog.lock", "RF_WATCHDOG_LOCK_FILE"),
        ("usb_pull", usb_pull, "/root/deck/run/usb_pull.lock", "USB_PULL_LOCK_FILE"),
        ("lte_decode", lte_decode, "/root/deck/run/lte_decode.lock", "LTE_DECODE_LOCK_FILE"),
    )

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_singleton_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_all_six_daemons_default_lock_paths_under_root_deck_run(self):
        for name, mod, expected, _env in self.MODULES:
            with self.subTest(daemon=name):
                self.assertEqual(mod.LOCK, expected)

    def test_shared_helper_creates_0700_dir_0600_lock_and_refuses_symlinks(self):
        run_dir = os.path.join(self.tmpdir, "run")
        lock_path = os.path.join(run_dir, "demo.lock")

        lf = state_io.acquire_singleton_lock(lock_path)
        self.assertIsNotNone(lf)
        try:
            self.assertEqual(stat.S_IMODE(os.lstat(run_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(lock_path).st_mode), 0o600)
            with open(lock_path, "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), str(os.getpid()))
            self.assertIsNone(state_io.acquire_singleton_lock(lock_path))
        finally:
            lf.close()

        # Symlink lockfile refused with ELOOP
        canary = os.path.join(self.tmpdir, "canary.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("KEEP-INTACT\n")
        sym_lock = os.path.join(run_dir, "sym.lock")
        os.symlink(canary, sym_lock)
        with self.assertRaises(OSError) as ctx:
            state_io.acquire_singleton_lock(sym_lock)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "KEEP-INTACT\n")

        # Symlink parent directory refused with ELOOP
        sym_dir = os.path.join(self.tmpdir, "sym_run")
        os.symlink(run_dir, sym_dir)
        with self.assertRaises(OSError) as ctx:
            state_io.acquire_singleton_lock(os.path.join(sym_dir, "child.lock"))
        self.assertEqual(ctx.exception.errno, errno.ELOOP)

    def test_second_instance_exits_immediately_on_contention_for_all_six_processes(self):
        for name, mod, _default_lock, _env in self.MODULES:
            with self.subTest(daemon=name):
                lock_path = os.path.join(self.tmpdir, f"{name}.lock")
                holder = mod.acquire_lock(lock_path)
                self.assertIsNotNone(holder)
                try:
                    entry = "m.loop()" if name == "lte_decode" else "m.main()"
                    code = (
                        f"import sys; sys.path.insert(0, {DECK_DIR!r}); sys.path.insert(0, {LTE_DIR!r}); "
                        f"import {name} as m; m.LOCK = {lock_path!r}; {entry}"
                    )
                    res = subprocess.run(
                        [sys.executable, "-c", code],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stderr)
                    self.assertIn("another instance holds", res.stdout)
                finally:
                    holder.close()

    def test_lte_decode_once_contention_and_clean_acquisition(self):
        lock_path = os.path.join(self.tmpdir, "lte_decode.lock")
        holder = lte_decode.acquire_lock(lock_path)
        self.assertIsNotNone(holder)
        try:
            code = (
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
                f"import lte_decode as m; m.LOCK = {lock_path!r}; m.main(['--once'])"
            )
            res = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, lte_decode.EXIT_BUSY)
            self.assertIn("another instance holds", res.stderr)
        finally:
            holder.close()

        # Once released, --once acquires cleanly and releases lock on exit
        code_ok = (
            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
            f"import lte_decode as m; m.LOCK = {lock_path!r}; "
            f"m.ensure_pycrate = lambda: True; "
            f"m.decode_once = lambda: {{'ok': True, 'busy': False}}; "
            f"m.main(['--once'])"
        )
        res_ok = subprocess.run(
            [sys.executable, "-c", code_ok],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
        reacquired = lte_decode.acquire_lock(lock_path)
        self.assertIsNotNone(reacquired)
        reacquired.close()

    def test_lte_watch_contended_startup_does_not_unlink_socket_or_modify_state(self):
        lock_path = os.path.join(self.tmpdir, "lte_watch.lock")
        sock_dir = os.path.join(self.tmpdir, "run_lte")
        os.makedirs(sock_dir, mode=0o700)
        sock_path = os.path.join(sock_dir, "diag.sock")
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        sentinel_state = {"status": "CAPTURE_ARMED", "bytes": 12345}
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(sentinel_state, fh)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        holder = lte_watch.acquire_lock(lock_path)
        self.assertIsNotNone(holder)
        try:
            code = (
                f"import sys; sys.path.insert(0, {DECK_DIR!r}); sys.path.insert(0, {LTE_DIR!r}); "
                f"import lte_watch as m; "
                f"m.LOCK = {lock_path!r}; m.SOCK_PATH = {sock_path!r}; m.STATE = {state_path!r}; "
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
            self.assertTrue(os.path.exists(sock_path), "contended lte_watch must not unlink diag.sock")
            with open(state_path, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), sentinel_state)
        finally:
            holder.close()
            srv.close()

    def test_lte_watch_open_diag_treats_flock_oserror_as_contention(self):
        fake_diag = os.path.join(self.tmpdir, "fake_diag")
        with open(fake_diag, "wb") as fh:
            fh.write(b"\x00")
        orig_diag = lte_watch.DIAG
        lte_watch.DIAG = fake_diag
        try:
            with mock.patch.object(
                lte_watch.fcntl,
                "flock",
                side_effect=OSError(errno.EAGAIN, "Resource temporarily unavailable"),
            ), mock.patch.object(lte_watch.subprocess, "run") as m_pkill:
                fd = lte_watch.open_diag()
            self.assertIsNone(fd)
            m_pkill.assert_not_called()
        finally:
            lte_watch.DIAG = orig_diag

    def test_rf_collector_and_rf_watchdog_use_atomic_write_json(self):
        with open(os.path.join(DECK_DIR, "rf_collector.py"), "r", encoding="utf-8") as fh:
            rc_src = fh.read()
        with open(os.path.join(DECK_DIR, "rf_watchdog.py"), "r", encoding="utf-8") as fh:
            rw_src = fh.read()

        self.assertNotIn('OUT + ".tmp"', rc_src)
        self.assertIn("atomic_write_json(OUT, st)", rc_src)
        self.assertNotIn('OUT + ".tmp"', rw_src)
        self.assertNotIn('BASE + ".tmp"', rw_src)
        self.assertIn("atomic_write_json(", rw_src)

        # Verify rf_watchdog.run_cycle writes OUT and BASE via atomic_write_json
        db_path = os.path.join(self.tmpdir, "rf.db")
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE wifi(bssid TEXT, ssid TEXT, mhz INT, rssi INT, cipher TEXT, last REAL)")
        con.execute("CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT)")
        con.execute("CREATE TABLE watch(key TEXT)")
        con.commit()
        con.close()

        out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        base_path = os.path.join(self.tmpdir, "watchdog.json")
        orig = (
            rf_watchdog.DB,
            rf_watchdog.STATE,
            rf_watchdog.LTE_STATE,
            rf_watchdog.OUT,
            rf_watchdog.BASE,
            rf_watchdog.WD_RESET,
            rf_watchdog.MIB_OBS,
            rf_watchdog.PAGING_OBS,
        )
        rf_watchdog.DB = db_path
        rf_watchdog.STATE = os.path.join(self.tmpdir, "missing_state.json")
        rf_watchdog.LTE_STATE = os.path.join(self.tmpdir, "missing_lte.json")
        rf_watchdog.OUT = out_path
        rf_watchdog.BASE = base_path
        rf_watchdog.WD_RESET = os.path.join(self.tmpdir, "missing_reset")
        rf_watchdog.MIB_OBS = os.path.join(self.tmpdir, "missing_mib.json")
        rf_watchdog.PAGING_OBS = os.path.join(self.tmpdir, "missing_paging.json")
        try:
            with mock.patch.object(
                rf_watchdog, "atomic_write_json", wraps=state_io.atomic_write_json
            ) as spy_atomic, mock.patch.object(rf_watchdog, "ha_push"):
                rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=True)
            written_paths = [call.args[0] for call in spy_atomic.call_args_list]
            self.assertEqual(written_paths, [out_path, base_path])
            self.assertTrue(os.path.exists(out_path))
            self.assertTrue(os.path.exists(base_path))
            self.assertFalse(os.path.exists(out_path + ".tmp"))
            self.assertFalse(os.path.exists(base_path + ".tmp"))
        finally:
            (
                rf_watchdog.DB,
                rf_watchdog.STATE,
                rf_watchdog.LTE_STATE,
                rf_watchdog.OUT,
                rf_watchdog.BASE,
                rf_watchdog.WD_RESET,
                rf_watchdog.MIB_OBS,
                rf_watchdog.PAGING_OBS,
            ) = orig


if __name__ == "__main__":
    unittest.main()
