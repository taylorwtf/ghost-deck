#!/usr/bin/env python3
"""Unit tests for select-based daemon waits and queued HA pushes."""

import errno
import json
import os
import queue
import select
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for d in (DECK_DIR, LTE_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import talk_ptt  # noqa: E402
import sensor_daemon  # noqa: E402
import lte_watch  # noqa: E402
import rf_watchdog  # noqa: E402

EVT = struct.Struct("<qqHHi")


def _nonblocking_pipe():
    r_fd, w_fd = os.pipe()
    os.set_blocking(r_fd, False)
    r_file = os.fdopen(r_fd, "rb", buffering=0)
    return r_file, w_fd


class TestTalkPttSelectWait(unittest.TestCase):
    def setUp(self):
        self._orig_gap = talk_ptt.GAP
        self._orig_active = talk_ptt.active
        self._orig_slots = set(talk_ptt.slots)
        self._orig_cur_slot = talk_ptt.cur_slot
        self._orig_touch_last = talk_ptt.touch_last
        self._orig_n_events = talk_ptt.n_events
        self._orig_rec_proc = talk_ptt.rec_proc
        self._orig_rec_start = talk_ptt.rec_start
        self._orig_rec_path = talk_ptt.rec_path

        talk_ptt.active = False
        talk_ptt.slots = set()
        talk_ptt.cur_slot = 0
        talk_ptt.touch_last = 0.0
        talk_ptt.n_events = 0
        talk_ptt.rec_proc = None
        talk_ptt.rec_start = None
        talk_ptt.rec_path = None

    def tearDown(self):
        talk_ptt.GAP = self._orig_gap
        talk_ptt.active = self._orig_active
        talk_ptt.slots = self._orig_slots
        talk_ptt.cur_slot = self._orig_cur_slot
        talk_ptt.touch_last = self._orig_touch_last
        talk_ptt.n_events = self._orig_n_events
        talk_ptt.rec_proc = self._orig_rec_proc
        talk_ptt.rec_start = self._orig_rec_start
        talk_ptt.rec_path = self._orig_rec_path

    def test_zero_idle_wakeups(self):
        ts_r, ts_w = _nonblocking_pipe()
        fp_r, fp_w = _nonblocking_pipe()
        stop_r, stop_w = os.pipe()
        wakes = 0

        def on_wake():
            nonlocal wakes
            wakes += 1

        nodes = {"/dev/input/event1": ts_r, "/dev/input/event2": fp_r}
        t = threading.Thread(
            target=talk_ptt.run_loop,
            kwargs={"nodes": nodes, "stop_fd": stop_r, "on_wake": on_wake},
            daemon=True,
        )
        t.start()
        try:
            time.sleep(0.35)
            os.write(stop_w, b"x")
            t.join(timeout=2)
            self.assertFalse(t.is_alive())
            self.assertEqual(wakes, 0)
        finally:
            ts_r.close()
            fp_r.close()
            for fd in (ts_w, fp_w, stop_r, stop_w):
                os.close(fd)

    def test_empty_nodes_does_not_call_select(self):
        with mock.patch.object(select, "select") as mock_sel:
            talk_ptt.run_loop({})
            mock_sel.assert_not_called()

    def test_touchscreen_down_up_and_fp_gap_release(self):
        ts_r, ts_w = _nonblocking_pipe()
        fp_r, fp_w = _nonblocking_pipe()
        stop_r, stop_w = os.pipe()
        talk_ptt.GAP = 0.15

        events_log = []
        done = threading.Event()

        def fake_start(now):
            talk_ptt.active = True
            talk_ptt.rec_start = now
            events_log.append(("start", None))

        def fake_stop(now, why):
            talk_ptt.active = False
            events_log.append(("stop", why))
            if why == "fp-gap":
                done.set()

        nodes = {"/dev/input/event1": ts_r, "/dev/input/event2": fp_r}
        with mock.patch.object(talk_ptt, "start_rec", side_effect=fake_start), \
             mock.patch.object(talk_ptt, "stop_rec", side_effect=fake_stop):
            t = threading.Thread(
                target=talk_ptt.run_loop,
                kwargs={"nodes": nodes, "stop_fd": stop_r},
                daemon=True,
            )
            t.start()
            try:
                # Touchscreen down (EV_ABS=3, ABS_MT_TRACKING_ID=57, val=10)
                os.write(ts_w, EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, 10))
                time.sleep(0.05)
                # Touchscreen up (val=-1)
                os.write(ts_w, EVT.pack(0, 0, 3, talk_ptt.TRACKING_ID, -1))
                time.sleep(0.05)
                # Fingerprint event -> should auto-release after GAP via fp-gap
                os.write(fp_w, EVT.pack(0, 0, 1, 100, 1))
                self.assertTrue(done.wait(timeout=1.5), f"fp-gap did not fire: {events_log}")
                os.write(stop_w, b"x")
                t.join(timeout=2)
            finally:
                ts_r.close()
                fp_r.close()
                for fd in (ts_w, fp_w, stop_r, stop_w):
                    os.close(fd)

        self.assertEqual(
            events_log,
            [("start", None), ("stop", "ts-up"), ("start", None), ("stop", "fp-gap")],
        )


class TestSensorDaemonSelectAndFile(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="sensor_daemon_test_")
        self.out_path = os.path.join(self.tmpdir, "sensors.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_idle_wakeups_1hz_and_single_open(self):
        acc_r, acc_w = _nonblocking_pipe()
        stop_r, stop_w = os.pipe()
        wakes = 0

        def on_wake():
            nonlocal wakes
            wakes += 1

        real_open = open
        open_count = 0

        def counting_open(path, *args, **kwargs):
            nonlocal open_count
            if path == self.out_path:
                open_count += 1
            return real_open(path, *args, **kwargs)

        t = threading.Thread(
            target=lambda: self._run_with_open(
                counting_open, {"accel": acc_r}, stop_r, on_wake
            ),
            daemon=True,
        )
        t.start()
        try:
            time.sleep(2.25)
            os.write(stop_w, b"x")
            t.join(timeout=2)
            self.assertFalse(t.is_alive())
        finally:
            acc_r.close()
            for fd in (acc_w, stop_r, stop_w):
                os.close(fd)

        # Initial immediate tick + 2 ticks at 1s and 2s -> 3 wakes (vs ~9 at 4 Hz)
        self.assertLessEqual(wakes, 4)
        self.assertGreaterEqual(wakes, 2)
        self.assertEqual(open_count, 1)

        with open(self.out_path) as f:
            lines = [json.loads(line) for line in f if line.strip()]
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual(lines[0]["type"], "sensor_tick")
        self.assertIn("accel", lines[0])

    def _run_with_open(self, open_fn, nodes, stop_r, on_wake):
        with mock.patch("builtins.open", side_effect=open_fn):
            sensor_daemon.run_loop(
                nodes, out_path=self.out_path, stop_fd=stop_r, on_wake=on_wake
            )

    def test_aggregates_events_and_reopens_on_oserror(self):
        acc_r, acc_w = _nonblocking_pipe()
        stop_r, stop_w = os.pipe()

        real_open = open
        open_calls = []

        class FlakyFile:
            def __init__(self, wrapped, fail_first):
                self._w = wrapped
                self._fail_first = fail_first

            def write(self, data):
                if self._fail_first:
                    self._fail_first = False
                    raise OSError(errno.ESTALE, "stale handle")
                return self._w.write(data)

            def flush(self):
                return self._w.flush()

            def close(self):
                return self._w.close()

        def flaky_open(path, *args, **kwargs):
            fh = real_open(path, *args, **kwargs)
            if path == self.out_path:
                open_calls.append(path)
                return FlakyFile(fh, fail_first=(len(open_calls) == 1))
            return fh

        # Pre-load two EV_ABS events before loop starts
        os.write(acc_w, EVT.pack(0, 0, 3, 0, -42))
        os.write(acc_w, EVT.pack(0, 0, 3, 1, 15))

        t = threading.Thread(
            target=lambda: self._run_with_open(
                flaky_open, {"accel": acc_r}, stop_r, None
            ),
            daemon=True,
        )
        t.start()
        try:
            time.sleep(0.2)
            os.write(stop_w, b"x")
            t.join(timeout=2)
            self.assertFalse(t.is_alive())
        finally:
            acc_r.close()
            for fd in (acc_w, stop_r, stop_w):
                os.close(fd)

        # Opened once initially, reopened once after OSError
        self.assertEqual(len(open_calls), 2)
        with open(self.out_path) as f:
            recs = [json.loads(line) for line in f if line.strip()]
        self.assertGreaterEqual(len(recs), 1)
        self.assertEqual(recs[0]["accel"]["n"], 2)
        self.assertEqual(recs[0]["accel"]["max_abs"], 42.0)
        self.assertEqual(recs[0]["accel"]["last"], 15)


class TestLteWatchPump(unittest.TestCase):
    def test_pump_survives_eagain_and_forwards_data_until_eof(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        dst, peer = socket.socketpair()
        peer.settimeout(2.0)
        st = {}

        # Inject a spurious BlockingIOError on the first os.read even after select
        real_read = os.read
        injected = {"done": False}

        def flaky_read(fd, n):
            if fd == r_fd and not injected["done"]:
                injected["done"] = True
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
            return real_read(fd, n)

        with mock.patch.object(os, "read", side_effect=flaky_read):
            t = threading.Thread(target=lte_watch.pump, args=(r_fd, dst, st), daemon=True)
            t.start()
            try:
                # Stay silent first (no data -> select waits, does not terminate pump)
                time.sleep(0.15)
                self.assertTrue(t.is_alive())
                # Send first payload (triggers injected EAGAIN, then succeeds on next loop)
                os.write(w_fd, b"DIAG-PKT-1")
                got1 = peer.recv(1024)
                self.assertEqual(got1, b"DIAG-PKT-1")
                # Send second payload
                os.write(w_fd, b"DIAG-PKT-2")
                got2 = peer.recv(1024)
                self.assertEqual(got2, b"DIAG-PKT-2")
                # Close write end -> real EOF -> pump breaks and shuts down dst
                os.close(w_fd)
                w_fd = -1
                eof = peer.recv(1024)
                self.assertEqual(eof, b"")
                t.join(timeout=2)
                self.assertFalse(t.is_alive())
            finally:
                if w_fd >= 0:
                    os.close(w_fd)
                os.close(r_fd)
                dst.close()
                peer.close()

        self.assertEqual(st.get("bytes"), len(b"DIAG-PKT-1") + len(b"DIAG-PKT-2"))


class _DelayedHAHandler(BaseHTTPRequestHandler):
    delay = 0.0
    fail_first = False
    received = []
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        if self.delay > 0:
            time.sleep(self.delay)
        with self.lock:
            if _DelayedHAHandler.fail_first:
                _DelayedHAHandler.fail_first = False
                self.send_response(500)
                self.end_headers()
                return
            _DelayedHAHandler.received.append((self.path, json.loads(body.decode("utf-8"))))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')


class TestRfWatchdogQueuedHA(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_test_")
        self.token_file = os.path.join(self.tmpdir, "ha_token")
        with open(self.token_file, "w") as f:
            f.write("test-ha-token\n")

        self._orig_url = rf_watchdog.HA_URL
        self._orig_tok = rf_watchdog.HA_TOKEN_FILE
        self._orig_timeout = rf_watchdog.HA_TIMEOUT
        self._orig_db = rf_watchdog.DB
        self._orig_state = rf_watchdog.STATE
        self._orig_base = rf_watchdog.BASE
        self._orig_out = rf_watchdog.OUT
        self._orig_cycle = rf_watchdog.CYCLE

        _DelayedHAHandler.delay = 0.0
        _DelayedHAHandler.fail_first = False
        _DelayedHAHandler.received.clear()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _DelayedHAHandler)
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

        rf_watchdog.HA_URL = f"http://127.0.0.1:{self.srv.server_port}"
        rf_watchdog.HA_TOKEN_FILE = self.token_file
        rf_watchdog.HA_TIMEOUT = 2

        # Drain any leftover queue items
        while True:
            try:
                rf_watchdog._ha_queue.get_nowait()
                rf_watchdog._ha_queue.task_done()
            except queue.Empty:
                break

    def tearDown(self):
        rf_watchdog.HA_URL = self._orig_url
        rf_watchdog.HA_TOKEN_FILE = self._orig_tok
        rf_watchdog.HA_TIMEOUT = self._orig_timeout
        rf_watchdog.DB = self._orig_db
        rf_watchdog.STATE = self._orig_state
        rf_watchdog.BASE = self._orig_base
        rf_watchdog.OUT = self._orig_out
        rf_watchdog.CYCLE = self._orig_cycle
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ha_push_non_blocking_with_delayed_server_and_survives_errors(self):
        _DelayedHAHandler.delay = 0.25
        _DelayedHAHandler.fail_first = True

        t0 = time.monotonic()
        rf_watchdog.ha_push("sensor.rfdeck_alert", "FAIL_FIRST", {"n": 1})
        rf_watchdog.ha_push("sensor.rfdeck_alert", "SUCCEED_SECOND", {"n": 2})
        elapsed = time.monotonic() - t0

        # Enqueue must be non-blocking
        self.assertLess(elapsed, 0.05)

        rf_watchdog._ha_queue.join()
        self.assertTrue(rf_watchdog._ha_worker.is_alive())
        self.assertEqual(len(_DelayedHAHandler.received), 1)
        path, payload = _DelayedHAHandler.received[0]
        self.assertEqual(path, "/api/states/sensor.rfdeck_alert")
        self.assertEqual(payload["state"], "SUCCEED_SECOND")

    def test_ha_push_drops_on_queue_full(self):
        gate = threading.Event()
        started = threading.Event()

        def blocking_send(entity, state, attrs):
            started.set()
            gate.wait(timeout=3.0)

        with mock.patch.object(rf_watchdog, "_ha_send", side_effect=blocking_send):
            rf_watchdog.ha_push("sensor.rfdeck_alert", "BLOCK", {})
            self.assertTrue(started.wait(timeout=1.0))

            t0 = time.monotonic()
            for i in range(100):
                rf_watchdog.ha_push("sensor.rfdeck_alert", f"MSG_{i}", {"i": i})
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 0.1)
            self.assertEqual(rf_watchdog._ha_queue.qsize(), 64)
            gate.set()
            rf_watchdog._ha_queue.join()

    def test_watchdog_cycle_not_stalled_by_unreachable_ha(self):
        # Blackhole TCP server: accepts connections and never replies
        bh = socket.socket()
        bh.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bh.bind(("127.0.0.1", 0))
        bh.listen(32)
        bh_port = bh.getsockname()[1]
        accepted = []

        def accept_all():
            while True:
                try:
                    c, _ = bh.accept()
                    accepted.append(c)
                except OSError:
                    break

        threading.Thread(target=accept_all, daemon=True).start()

        db_path = os.path.join(self.tmpdir, "rf.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE wifi (bssid TEXT, ssid TEXT, mhz INT, rssi INT, cipher TEXT, last REAL)"
        )
        conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.execute("CREATE TABLE watch (key TEXT)")
        now_ts = time.time()
        for i in range(10):
            conn.execute(
                "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?)",
                (f"aa:bb:cc:dd:ee:{i:02x}", f"NET_{i}", 2412, -50, "WPA2", now_ts),
            )
        conn.commit()
        conn.close()

        rf_watchdog.DB = db_path
        rf_watchdog.STATE = os.path.join(self.tmpdir, "deck_state.json")
        rf_watchdog.BASE = os.path.join(self.tmpdir, "watchdog.json")
        rf_watchdog.OUT = os.path.join(self.tmpdir, "watchdog_state.json")
        rf_watchdog.HA_URL = f"http://127.0.0.1:{bh_port}"
        rf_watchdog.HA_TIMEOUT = 1
        rf_watchdog.CYCLE = 0.2

        try:
            t0 = time.monotonic()
            rf_watchdog.main(max_cycles=1)
            cycle_dur = time.monotonic() - t0
            # With 10 alerts + 1 heartbeat, synchronous pushes would take >10s;
            # queued pushes must keep cycle duration close to CYCLE (0.2s).
            self.assertLess(cycle_dur, 1.0)
            self.assertTrue(os.path.exists(rf_watchdog.OUT))
            with open(rf_watchdog.OUT) as f:
                out_data = json.load(f)
            self.assertEqual(out_data["baseline_bssids"], 10)
        finally:
            # Drain remaining queued items so worker doesn't linger
            while True:
                try:
                    rf_watchdog._ha_queue.get_nowait()
                    rf_watchdog._ha_queue.task_done()
                except queue.Empty:
                    break
            bh.close()
            for c in accepted:
                c.close()


if __name__ == "__main__":
    unittest.main()
