#!/usr/bin/env python3
"""Unit and fault-injection tests for deck/daemon_runner.py and the four refactored daemons."""

import io
import json
import os
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import daemon_runner  # noqa: E402
import lte_decode  # noqa: E402
import rf_collector  # noqa: E402
import talk_ptt  # noqa: E402
import usb_pull  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class TestDaemonRunnerCore(unittest.TestCase):
    def test_backoff_increases_to_cap_and_resets_on_recovery(self):
        clock = FakeClock()
        stderr = io.StringIO()
        sleeps = []
        outcomes = [
            RuntimeError("fail-1"),
            RuntimeError("fail-2"),
            RuntimeError("fail-3"),
            RuntimeError("fail-4"),
            None,
            None,
        ]
        idx = [0]

        def cycle():
            i = idx[0]
            idx[0] += 1
            if outcomes[i] is not None:
                raise outcomes[i]

        def fake_sleep(delay):
            sleeps.append(delay)
            clock.advance(delay)

        runner = daemon_runner.DaemonRunner(
            name="test_daemon",
            cycle_fn=cycle,
            interval_s=5.0,
            backoff_base_s=1.0,
            backoff_max_s=4.0,
            backoff_factor=2.0,
            jitter_ratio=0.0,
            log_interval_s=0.0,
            install_signals=False,
            clock=clock,
            sleep_fn=fake_sleep,
            stderr=stderr,
        )
        status = runner.run(max_cycles=6)

        # Delays after each cycle (5 sleeps between 6 cycles):
        # fail-1 -> 1.0, fail-2 -> 2.0, fail-3 -> 4.0, fail-4 -> 4.0 (capped), ok -> 5.0
        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 4.0, 5.0])
        self.assertEqual(status["cycles"], 6)
        self.assertEqual(status["total_errors"], 4)
        self.assertEqual(status["consecutive_errors"], 0)
        self.assertEqual(status["current_backoff_s"], 0.0)

        lines = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        events = [r["event"] for r in lines]
        self.assertEqual(events, ["fault", "fault", "fault", "fault", "recovered"])
        self.assertEqual(lines[-1]["prior_errors"], 4)

    def test_backoff_jitter_is_bounded_by_max_cap(self):
        runner = daemon_runner.DaemonRunner(
            name="jitter_test",
            cycle_fn=lambda: None,
            interval_s=1.0,
            backoff_base_s=2.0,
            backoff_max_s=10.0,
            backoff_factor=2.0,
            jitter_ratio=0.25,
            rand_fn=lambda: 1.0,  # maximum positive jitter
            install_signals=False,
        )
        # Raw 2 * 2^3 = 16 -> capped at 10; even with +25% jitter must not exceed 10.0
        self.assertLessEqual(runner.compute_backoff(4), 10.0)
        # With rand=0.0 (minimum negative jitter): 10 * 0.75 = 7.5
        runner._rand_fn = lambda: 0.0
        self.assertAlmostEqual(runner.compute_backoff(4), 7.5)

    def test_rate_limited_fault_logging_suppresses_repeats(self):
        clock = FakeClock()
        stderr = io.StringIO()

        def failing_cycle():
            raise OSError("disk busy")

        def fake_sleep(delay):
            clock.advance(5.0)

        runner = daemon_runner.DaemonRunner(
            name="rate_test",
            cycle_fn=failing_cycle,
            interval_s=1.0,
            backoff_base_s=1.0,
            backoff_max_s=5.0,
            jitter_ratio=0.0,
            log_interval_s=30.0,
            install_signals=False,
            clock=clock,
            sleep_fn=fake_sleep,
            stderr=stderr,
        )
        # 8 cycles at t=1000, 1005, 1010, 1015, 1020, 1025, 1030, 1035
        # Emits at t=1000 (1st) and t=1030 (after 30s, with suppressed=5)
        runner.run(max_cycles=8)

        lines = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["error"], "disk busy")
        self.assertNotIn("suppressed", lines[0])
        self.assertEqual(lines[1]["suppressed"], 5)

    def test_graceful_shutdown_on_sigterm_and_sigint_subprocess(self):
        script = (
            "import sys; sys.path.insert(0, %r); "
            "from daemon_runner import DaemonRunner; "
            "r = DaemonRunner('sig_test', lambda: (print('READY', flush=True)), "
            "interval_s=60.0); "
            "r.run()"
        ) % (DECK_DIR,)

        for sig, expected_reason in ((signal.SIGTERM, "SIGTERM"), (signal.SIGINT, "SIGINT")):
            with self.subTest(signal=expected_reason):
                with subprocess.Popen(
                    [sys.executable, "-u", "-c", script],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ) as proc:
                    try:
                        line = proc.stdout.readline().strip()
                        self.assertEqual(line, "READY")
                        proc.send_signal(sig)
                        rc = proc.wait(timeout=5)
                        self.assertEqual(rc, 0)
                        err = proc.stderr.read().strip()
                        records = [json.loads(ln) for ln in err.splitlines() if ln.strip()]
                        self.assertTrue(
                            any(r.get("event") == "shutdown" and r.get("reason") == expected_reason for r in records),
                            f"Expected shutdown log for {expected_reason}, got: {records}",
                        )
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait()

    def test_safe_listdir_stats_ignores_vanished_files(self):
        tmpdir = tempfile.mkdtemp(prefix="daemon_runner_stat_")
        try:
            keep = os.path.join(tmpdir, "keep.dlf")
            vanish = os.path.join(tmpdir, "vanish.dlf")
            with open(keep, "wb") as fh:
                fh.write(b"12345")
            with open(vanish, "wb") as fh:
                fh.write(b"67890")

            real_stat = os.stat
            unlinked = [False]

            def racing_stat(path, *args, **kwargs):
                if path == vanish and not unlinked[0]:
                    unlinked[0] = True
                    os.unlink(vanish)
                return real_stat(path, *args, **kwargs)

            with mock.patch("os.stat", side_effect=racing_stat):
                entries = daemon_runner.safe_listdir_stats(tmpdir)

            self.assertEqual([e.path for e in entries], [keep])
            self.assertEqual(entries[0].size, 5)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_atomic_write_json_writes_and_cleans_up_on_error(self):
        tmpdir = tempfile.mkdtemp(prefix="daemon_runner_json_")
        try:
            target = os.path.join(tmpdir, "state.json")
            daemon_runner.atomic_write_json(target, {"ok": True, "n": 42})
            with open(target, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"ok": True, "n": 42})
            self.assertEqual(os.listdir(tmpdir), ["state.json"])

            # Simulate failure during os.replace and ensure tmp file is cleaned up
            with mock.patch("os.replace", side_effect=OSError("simulated replace fail")):
                with self.assertRaises(OSError):
                    daemon_runner.atomic_write_json(target, {"ok": False})
            self.assertEqual(os.listdir(tmpdir), ["state.json"])
            with open(target, "r", encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"ok": True, "n": 42})
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestRfCollectorFaultInjection(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.lte_state = os.path.join(self.tmpdir, "lte_state.json")
        self.side = os.path.join(self.tmpdir, "rf_state.json")
        self.orig = (
            rf_collector.DB,
            rf_collector.DB_TIMEOUT,
            rf_collector.OUT,
            rf_collector.LTE_STATE,
            rf_collector.SIDE,
        )
        rf_collector.DB = self.db_path
        rf_collector.DB_TIMEOUT = 0.05
        rf_collector.OUT = self.out_path
        rf_collector.LTE_STATE = self.lte_state
        rf_collector.SIDE = self.side

    def tearDown(self):
        (
            rf_collector.DB,
            rf_collector.DB_TIMEOUT,
            rf_collector.OUT,
            rf_collector.LTE_STATE,
            rf_collector.SIDE,
        ) = self.orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_survives_locked_sqlite_and_resumes_writing_deck_state(self):
        # Initialize DB first so tables exist, then hold an EXCLUSIVE lock from another connection
        init_conn = rf_collector.db_init()
        init_conn.close()

        blocker = sqlite3.connect(self.db_path, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")

        db_ref = [None]
        stderr = io.StringIO()
        sleeps = []
        scan_result = "bssid / frequency / signal level / flags / ssid\naa:bb:cc:dd:ee:ff\t2412\t0\t-55\t[WPA2]\tGhostNet"

        def on_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) == 2:
                # Release lock after two locked cycles
                blocker.execute("ROLLBACK")
                blocker.close()

        runner = daemon_runner.DaemonRunner(
            name="rf_collector",
            cycle_fn=lambda: rf_collector.collect_once(db_ref, {}),
            interval_s=15.0,
            min_interval_s=1.0,
            fixed_rate=True,
            backoff_base_s=0.5,
            backoff_max_s=10.0,
            jitter_ratio=0.0,
            log_interval_s=0.0,
            install_signals=False,
            sleep_fn=on_sleep,
            stderr=stderr,
        )
        try:
            with mock.patch.object(rf_collector, "ensure_socks_mount"), \
                 mock.patch.object(rf_collector, "wpa", return_value=scan_result), \
                 mock.patch.object(rf_collector, "usb_poll", side_effect=lambda db, st: st.update({"rtl_sdr": "STANDBY_NOT_PRESENT", "sdcard": "STANDBY"})):
                status = runner.run(max_cycles=3)
        finally:
            rf_collector._reset_db(db_ref)
            try:
                blocker.close()
            except Exception:
                pass

        self.assertEqual(status["cycles"], 3)
        self.assertEqual(status["total_errors"], 2)
        self.assertEqual(status["consecutive_errors"], 0)
        self.assertEqual(sleeps, [0.5, 1.0])

        # deck_state.json must exist and match expected schema after lock cleared
        self.assertTrue(os.path.exists(self.out_path))
        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["wifi"], "LIVE")
        self.assertEqual(state["wifi_networks"], 1)
        self.assertEqual(state["ble"], "STANDBY_STACK_LOCKED")
        self.assertEqual(state["gnss"], "STANDBY_NO_CLIENT_PATH")
        self.assertIn("ts", state)

        logs = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        self.assertEqual(logs[0]["error_type"], "OperationalError")
        self.assertEqual(logs[-1]["event"], "recovered")


class TestUsbPullFaultInjection(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="usb_pull_test_")
        self.ring_dir = os.path.join(self.tmpdir, "usb_ring")
        self.state_path = os.path.join(self.tmpdir, "usb_pull_state.json")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.orig = (usb_pull.OUT, usb_pull.STATE, usb_pull.CAP)
        usb_pull.OUT = self.ring_dir
        usb_pull.STATE = self.state_path
        usb_pull.CAP = 100

    def tearDown(self):
        usb_pull.OUT, usb_pull.STATE, usb_pull.CAP = self.orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sync_survives_file_vanishing_during_ring_trimming(self):
        f_old = os.path.join(self.ring_dir, "old.dlf")
        f_new = os.path.join(self.ring_dir, "new.dlf")
        f_vanish = os.path.join(self.ring_dir, "vanish.dlf")

        with open(f_old, "wb") as fh:
            fh.write(b"a" * 80)
        with open(f_new, "wb") as fh:
            fh.write(b"b" * 80)
        with open(f_vanish, "wb") as fh:
            fh.write(b"c" * 80)

        os.utime(f_old, (1000, 1000))
        os.utime(f_vanish, (1500, 1500))
        os.utime(f_new, (2000, 2000))

        real_stat = os.stat
        unlinked = [False]

        def racing_stat(path, *args, **kwargs):
            if path == f_vanish and not unlinked[0]:
                unlinked[0] = True
                os.unlink(f_vanish)
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(usb_pull, "listing", return_value=[]), \
             mock.patch("os.stat", side_effect=racing_stat):
            got = usb_pull.sync()

        self.assertEqual(got, 0)
        # f_new (80B) kept, f_old (80B -> tot 160 > 100) trimmed, f_vanish already gone
        self.assertTrue(os.path.exists(f_new))
        self.assertFalse(os.path.exists(f_old))
        self.assertFalse(os.path.exists(f_vanish))

        with open(self.state_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["pulled"], 0)
        self.assertEqual(state["files"], 1)
        self.assertIn("ts", state)


class TestTalkPttFaultInjection(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="talk_ptt_test_")
        self.orig = (
            talk_ptt.TALK_DIR,
            talk_ptt.TALK_JSONL,
            talk_ptt.ALERTS,
            talk_ptt.TINYCAP,
            talk_ptt.nodes,
            talk_ptt.rec_proc,
            talk_ptt.rec_start,
            talk_ptt.rec_path,
            talk_ptt.n_events,
            talk_ptt.slots,
            talk_ptt.cur_slot,
            talk_ptt.touch_last,
            talk_ptt.active,
            talk_ptt._fault_log,
        )
        talk_ptt.TALK_DIR = os.path.join(self.tmpdir, "talk")
        os.makedirs(talk_ptt.TALK_DIR, exist_ok=True)
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
        talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
        talk_ptt.TINYCAP = os.path.join(self.tmpdir, "nonexistent_tinycap")
        talk_ptt.nodes = {}
        talk_ptt.rec_proc = None
        talk_ptt.rec_start = None
        talk_ptt.rec_path = None
        talk_ptt.n_events = 0
        talk_ptt.slots = set()
        talk_ptt.cur_slot = 0
        talk_ptt.touch_last = 0.0
        talk_ptt.active = False

    def tearDown(self):
        (
            talk_ptt.TALK_DIR,
            talk_ptt.TALK_JSONL,
            talk_ptt.ALERTS,
            talk_ptt.TINYCAP,
            talk_ptt.nodes,
            talk_ptt.rec_proc,
            talk_ptt.rec_start,
            talk_ptt.rec_path,
            talk_ptt.n_events,
            talk_ptt.slots,
            talk_ptt.cur_slot,
            talk_ptt.touch_last,
            talk_ptt.active,
            talk_ptt._fault_log,
        ) = self.orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_tinycap_clears_active_and_continues_processing_events(self):
        stderr = io.StringIO()
        talk_ptt._fault_log = daemon_runner.RateLimitedFaultLogger("talk_ptt", log_interval_s=0.0, stderr=stderr)

        # Pack touch down (typ=3, code=TRACKING_ID, val=1) and touch up (val=-1)
        ev_down = talk_ptt.EVT.pack(1, 0, 3, talk_ptt.TRACKING_ID, 1)
        ev_up = talk_ptt.EVT.pack(2, 0, 3, talk_ptt.TRACKING_ID, -1)
        stream = io.BytesIO(ev_down + ev_up)
        talk_ptt.nodes = {"/dev/input/event1": stream}

        sleeps = []
        runner = daemon_runner.DaemonRunner(
            name="talk_ptt",
            cycle_fn=talk_ptt.poll_once,
            interval_s=talk_ptt.POLL_S,
            install_signals=False,
            sleep_fn=sleeps.append,
            stderr=stderr,
        )
        status = runner.run(max_cycles=2)

        self.assertEqual(status["total_errors"], 0)
        self.assertEqual(sleeps, [0.05])
        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.rec_proc)
        self.assertEqual(talk_ptt.slots, set())

        # Verify fault was logged for missing tinycap
        logs = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        self.assertTrue(any(r["context"] == "start_rec" and r["error_type"] == "FileNotFoundError" for r in logs))

        # Now feed a subsequent event with a working subprocess mock and confirm processing continues
        fake_proc = mock.MagicMock()
        stream2 = io.BytesIO(ev_down)
        talk_ptt.nodes = {"/dev/input/event1": stream2}
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            talk_ptt.poll_once()
        self.assertTrue(talk_ptt.active)
        self.assertIs(talk_ptt.rec_proc, fake_proc)

    def test_stop_rec_survives_jsonl_write_oserror(self):
        stderr = io.StringIO()
        talk_ptt._fault_log = daemon_runner.RateLimitedFaultLogger("talk_ptt", log_interval_s=0.0, stderr=stderr)
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "no_such_dir", "talk.jsonl")
        talk_ptt.ALERTS = os.path.join(self.tmpdir, "no_such_dir", "alerts.jsonl")

        fake_proc = mock.MagicMock()
        talk_ptt.rec_proc = fake_proc
        talk_ptt.rec_start = time.time() - 1.0
        talk_ptt.rec_path = os.path.join(self.tmpdir, "missing.wav")
        talk_ptt.active = True

        talk_ptt.stop_rec(time.time(), "ts-up")

        self.assertFalse(talk_ptt.active)
        self.assertIsNone(talk_ptt.rec_proc)
        logs = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        contexts = {r["context"] for r in logs}
        self.assertIn("stop_rec_talk_jsonl", contexts)
        self.assertIn("stop_rec_alerts_jsonl", contexts)


class TestLteDecodeFaultInjection(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_decode_test_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.orig = (
            lte_decode.RING,
            lte_decode.RFDB,
            lte_decode.DB_TIMEOUT,
            lte_decode.LTE_STATE,
            lte_decode.STATE_F,
            lte_decode.CELLS_F,
            lte_decode.PHY_F,
            lte_decode.MIB_F,
            lte_decode.PAGE_F,
            lte_decode._fault_log,
        )
        lte_decode.RING = self.ring_dir
        lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
        lte_decode.DB_TIMEOUT = 0.05
        lte_decode.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        lte_decode.STATE_F = os.path.join(self.tmpdir, "decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
        lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")
        lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")

    def tearDown(self):
        (
            lte_decode.RING,
            lte_decode.RFDB,
            lte_decode.DB_TIMEOUT,
            lte_decode.LTE_STATE,
            lte_decode.STATE_F,
            lte_decode.CELLS_F,
            lte_decode.PHY_F,
            lte_decode.MIB_F,
            lte_decode.PAGE_F,
            lte_decode._fault_log,
        ) = self.orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_loop_survives_db_upsert_obs_failure_and_updates_lte_state(self):
        stderr = io.StringIO()
        lte_decode._fault_log = daemon_runner.RateLimitedFaultLogger("lte_decode", log_interval_s=0.0, stderr=stderr)
        # Seed known cells so decode_once attempts db_upsert_obs
        with open(lte_decode.CELLS_F, "w", encoding="utf-8") as fh:
            json.dump([{"pci": 123, "earfcn": 500, "src": "diag", "ch": "BCCH_DL_SCH", "t": time.time()}], fh)

        runner = daemon_runner.DaemonRunner(
            name="lte_decode",
            cycle_fn=lte_decode.decode_once,
            interval_s=120.0,
            install_signals=False,
            sleep_fn=lambda _: None,
            stderr=stderr,
        )
        with mock.patch.object(lte_decode, "ensure_pycrate", return_value=False), \
             mock.patch.object(lte_decode, "db_upsert_obs", side_effect=sqlite3.OperationalError("database is locked")):
            status = runner.run(max_cycles=2)

        self.assertEqual(status["cycles"], 2)
        self.assertTrue(os.path.exists(lte_decode.LTE_STATE))
        with open(lte_decode.LTE_STATE, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["state"], "DIAG_SIB_LIVE")
        self.assertEqual(len(st["cells"]), 1)

        logs = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        self.assertTrue(any(r["context"] == "db_upsert_obs" and r["error_type"] == "OperationalError" for r in logs))

    def test_loop_survives_lte_state_write_failure(self):
        stderr = io.StringIO()
        lte_decode._fault_log = daemon_runner.RateLimitedFaultLogger("lte_decode", log_interval_s=0.0, stderr=stderr)
        lte_decode.LTE_STATE = os.path.join(self.tmpdir, "no_such_dir", "lte_state.json")

        calls = [0]

        def bounded_decode():
            lte_decode.decode_once()
            calls[0] += 1
            if calls[0] >= 2:
                runner.stop("test_done")

        runner = daemon_runner.DaemonRunner(
            name="lte_decode",
            cycle_fn=bounded_decode,
            interval_s=120.0,
            install_signals=False,
            sleep_fn=lambda _: None,
            stderr=stderr,
        )
        with mock.patch.object(lte_decode, "ensure_pycrate", return_value=False):
            status = lte_decode.loop(runner=runner)

        self.assertEqual(status["cycles"], 2)
        logs = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        self.assertTrue(any(r["context"] == "lte_state_write" for r in logs))

    def test_decode_once_skips_vanished_ring_file(self):
        stderr = io.StringIO()
        lte_decode._fault_log = daemon_runner.RateLimitedFaultLogger("lte_decode", log_interval_s=0.0, stderr=stderr)
        f_vanish = os.path.join(self.ring_dir, "001.dlf")
        f_good = os.path.join(self.ring_dir, "002.dlf")
        with open(f_vanish, "wb") as fh:
            fh.write(b"\x00" * 24)
        with open(f_good, "wb") as fh:
            fh.write(b"\x00" * 24)

        real_getsize = os.path.getsize

        def racing_getsize(path):
            if path == f_vanish and os.path.exists(f_vanish):
                os.unlink(f_vanish)
            return real_getsize(path)

        with mock.patch("os.path.getsize", side_effect=racing_getsize):
            lte_decode.decode_once()

        self.assertTrue(os.path.exists(lte_decode.LTE_STATE))
        logs = [json.loads(ln) for ln in stderr.getvalue().strip().splitlines()]
        self.assertTrue(any(r["context"] == "ring_read" and r["error_type"] == "FileNotFoundError" for r in logs))

    def test_cli_once_flag_still_works(self):
        script = (
            "import sys; sys.path.insert(0, %r); "
            "import lte_decode; "
            "lte_decode.RING = %r; "
            "lte_decode.RFDB = %r; "
            "lte_decode.LTE_STATE = %r; "
            "lte_decode.STATE_F = %r; "
            "lte_decode.CELLS_F = %r; "
            "lte_decode.ensure_pycrate = lambda: False; "
            "lte_decode.decode_once()"
        ) % (
            DECK_DIR,
            self.ring_dir,
            lte_decode.RFDB,
            lte_decode.LTE_STATE,
            lte_decode.STATE_F,
            lte_decode.CELLS_F,
        )
        res = subprocess.run(
            [sys.executable, "-u", "-c", script, "--once"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertIn("rrc_parsed", summary)
        self.assertTrue(os.path.exists(lte_decode.LTE_STATE))


if __name__ == "__main__":
    unittest.main()
