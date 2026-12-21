#!/usr/bin/env python3
"""Unit and integration tests for deck/sensor_daemon.py."""

import errno
import json
import os
import select
import shutil
import signal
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

import sensor_daemon  # noqa: E402

EV_SYN = 0
EV_KEY = 1
EV_ABS = 3
SYN_REPORT = 0
ABS_X = 0
ABS_Y = 1
ABS_Z = 2


def _pack_ev(typ, code, val, sec=1700000000, usec=0):
    return sensor_daemon.EVT.pack(sec, usec, typ, code, val)


def _read_jsonl(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class TestReadEvNonblocking(unittest.TestCase):
    def test_read_ev_handles_none_eagain_ewouldblock_eof_and_short(self):
        class StubFile:
            def __init__(self, action):
                self._action = action

            def read(self, _n):
                return self._action()

        self.assertIsNone(sensor_daemon.read_ev(StubFile(lambda: None)))
        self.assertIsNone(sensor_daemon.read_ev(StubFile(lambda: b"")))
        self.assertIsNone(sensor_daemon.read_ev(StubFile(lambda: b"\x00" * 12)))

        def raise_blocking():
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

        def raise_eagain():
            raise OSError(errno.EAGAIN, "EAGAIN")

        def raise_ewouldblock():
            raise OSError(errno.EWOULDBLOCK, "EWOULDBLOCK")

        self.assertIsNone(sensor_daemon.read_ev(StubFile(raise_blocking)))
        self.assertIsNone(sensor_daemon.read_ev(StubFile(raise_eagain)))
        self.assertIsNone(sensor_daemon.read_ev(StubFile(raise_ewouldblock)))

        frame = _pack_ev(EV_ABS, ABS_X, 1000)
        self.assertEqual(
            sensor_daemon.read_ev(StubFile(lambda: frame)),
            (EV_ABS, ABS_X, 1000),
        )

    def test_read_ev_on_real_empty_nonblocking_pipe_returns_none(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        rf = os.fdopen(r_fd, "rb", buffering=0)
        try:
            self.assertIsNone(sensor_daemon.read_ev(rf))
            os.write(w_fd, _pack_ev(EV_ABS, ABS_Z, -42))
            self.assertEqual(sensor_daemon.read_ev(rf), (EV_ABS, ABS_Z, -42))
            self.assertIsNone(sensor_daemon.read_ev(rf))
        finally:
            rf.close()
            os.close(w_fd)


class TestSensorDaemonSelectDrainAndPerAxis(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_sensor_daemon_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)

    def test_400_evdev_frames_in_1s_drain_with_zero_backlog(self):
        """Feed 400 synthetic 24-byte evdev frames (100 Hz 3-axis IMU + SYN) in 1.0s
        and verify all 400 frames drain with zero unread backlog."""
        log_path = os.path.join(self.tmpdir, "sensors.jsonl")
        writer = sensor_daemon.open_log_writer(path=log_path, max_bytes=1024 * 1024, backup_count=1)
        r_fd, w_fd = os.pipe()
        wake_r, wake_w = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        rf = os.fdopen(r_fd, "rb", buffering=0)

        stop_flag = {"stop": False}

        def loop_worker():
            sensor_daemon.run_loop(
                {"accel": rf},
                writer,
                stop_check=lambda: stop_flag["stop"],
                wake_fd=wake_r,
                tick_interval=1.0,
                max_events_per_wake=4096,
            )

        t = threading.Thread(target=loop_worker, daemon=True)
        try:
            t.start()
            # 100 samples * 4 frames (ABS_X, ABS_Y, ABS_Z, SYN_REPORT) = 400 frames in < 1.0s
            batch = bytearray()
            for i in range(100):
                batch.extend(_pack_ev(EV_ABS, ABS_X, 100 + i))
                batch.extend(_pack_ev(EV_ABS, ABS_Y, -200 - i))
                batch.extend(_pack_ev(EV_ABS, ABS_Z, 300 + i))
                batch.extend(_pack_ev(EV_SYN, SYN_REPORT, 0))
            self.assertEqual(len(batch), 400 * sensor_daemon.EVT.size)

            # Write in 10 chunks over ~0.4s to simulate streaming 100 Hz IMU frames
            chunk_size = 40 * sensor_daemon.EVT.size
            for off in range(0, len(batch), chunk_size):
                os.write(w_fd, batch[off : off + chunk_size])
                time.sleep(0.04)

            # Wait for the 1.0s sensor_tick to be written
            deadline = time.monotonic() + 2.0
            rows = []
            while time.monotonic() < deadline:
                if os.path.isfile(log_path):
                    rows = _read_jsonl(log_path)
                    if rows:
                        break
                time.sleep(0.02)

            stop_flag["stop"] = True
            os.write(wake_w, b"\x00")
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive(), "run_loop thread did not stop promptly")

            # Verify zero unread backlog remains in the pipe
            ready, _, _ = select.select([rf.fileno()], [], [], 0.0)
            self.assertEqual(ready, [], "Unread bytes remain in evdev pipe")
            self.assertIsNone(sensor_daemon.read_ev(rf))

            rows = _read_jsonl(log_path)
            ticks = [r for r in rows if r.get("type") == "sensor_tick"]
            self.assertGreaterEqual(len(ticks), 1)

            # All 300 EV_ABS frames (100 per axis) + 100 EV_SYN frames were drained
            total_n = sum(r["accel"]["n"] for r in ticks)
            total_x = sum(r["accel"]["axes"]["0"]["n"] for r in ticks)
            total_y = sum(r["accel"]["axes"]["1"]["n"] for r in ticks)
            total_z = sum(r["accel"]["axes"]["2"]["n"] for r in ticks)
            self.assertEqual(total_n, 300)
            self.assertEqual(total_x, 100)
            self.assertEqual(total_y, 100)
            self.assertEqual(total_z, 100)
            self.assertEqual(ticks[-1]["accel"]["axes"]["0"]["last"], 199)
            self.assertEqual(ticks[-1]["accel"]["axes"]["1"]["last"], -299)
            self.assertEqual(ticks[-1]["accel"]["axes"]["2"]["last"], 399)
        finally:
            stop_flag["stop"] = True
            try:
                os.write(wake_w, b"\x00")
            except OSError:
                pass
            t.join(timeout=2.0)
            rf.close()
            os.close(w_fd)
            os.close(wake_r)
            os.close(wake_w)
            writer.close()

    def test_per_axis_abs_x_and_abs_z_preserved_and_reset_between_ticks(self):
        """Emit ABS_X=1000 followed by ABS_Z=5; verify per-axis values are preserved,
        top-level keys remain backward compatible, and counters reset while retaining last."""
        log_path = os.path.join(self.tmpdir, "sensors_axes.jsonl")
        writer = sensor_daemon.open_log_writer(path=log_path, max_bytes=1024 * 1024, backup_count=1)
        r_fd, w_fd = os.pipe()
        wake_r, wake_w = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        rf = os.fdopen(r_fd, "rb", buffering=0)

        stop_flag = {"stop": False}

        def loop_worker():
            sensor_daemon.run_loop(
                {"accel": rf},
                writer,
                stop_check=lambda: stop_flag["stop"],
                wake_fd=wake_r,
                tick_interval=0.1,
                max_events_per_wake=4096,
            )

        t = threading.Thread(target=loop_worker, daemon=True)
        try:
            t.start()
            os.write(w_fd, _pack_ev(EV_ABS, ABS_X, 1000) + _pack_ev(EV_ABS, ABS_Z, 5))

            deadline = time.monotonic() + 2.0
            ticks = []
            while time.monotonic() < deadline:
                if os.path.isfile(log_path):
                    ticks = [r for r in _read_jsonl(log_path) if r.get("type") == "sensor_tick"]
                    if len(ticks) >= 2:
                        break
                time.sleep(0.02)

            stop_flag["stop"] = True
            os.write(wake_w, b"\x00")
            t.join(timeout=2.0)

            self.assertGreaterEqual(len(ticks), 2)
            first = ticks[0]["accel"]
            self.assertEqual(first["n"], 2)
            self.assertEqual(first["max_abs"], 1000)
            self.assertEqual(first["last"], 5)
            self.assertEqual(first["axes"]["0"], {"n": 1, "max_abs": 1000, "last": 1000})
            self.assertEqual(first["axes"]["2"], {"n": 1, "max_abs": 5, "last": 5})

            second = ticks[1]["accel"]
            self.assertEqual(second["n"], 0)
            self.assertEqual(second["max_abs"], 0.0)
            self.assertEqual(second["last"], 5)
            self.assertEqual(second["axes"]["0"], {"n": 0, "max_abs": 0.0, "last": 1000})
            self.assertEqual(second["axes"]["2"], {"n": 0, "max_abs": 0.0, "last": 5})
        finally:
            stop_flag["stop"] = True
            try:
                os.write(wake_w, b"\x00")
            except OSError:
                pass
            t.join(timeout=2.0)
            rf.close()
            os.close(w_fd)
            os.close(wake_r)
            os.close(wake_w)
            writer.close()

    def test_drain_node_respects_per_wake_safety_cap(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        rf = os.fdopen(r_fd, "rb", buffering=0)
        try:
            payload = b"".join(_pack_ev(EV_KEY, 115, i) for i in range(20))
            os.write(w_fd, payload)

            agg = sensor_daemon.make_agg(["accel"])
            drained1, closed1 = sensor_daemon.drain_node(rf, agg, "accel", max_events=8)
            self.assertEqual(drained1, 8)
            self.assertFalse(closed1)
            self.assertEqual(agg["accel"]["n"], 8)
            self.assertEqual(agg["accel"]["axes"]["115"]["n"], 8)

            drained2, closed2 = sensor_daemon.drain_node(rf, agg, "accel", max_events=100)
            self.assertEqual(drained2, 12)
            self.assertFalse(closed2)
            self.assertEqual(agg["accel"]["n"], 20)
            self.assertEqual(agg["accel"]["axes"]["115"]["last"], 19)
        finally:
            rf.close()
            os.close(w_fd)

    def test_sigterm_flushes_pending_counts_closes_writer_and_exits_zero(self):
        """Send SIGTERM during an active daemon loop; verify pending counts are
        flushed in a final sensor_tick, lock is released, and exit code is 0."""
        lock_path = os.path.join(self.tmpdir, "sensor_daemon.lock")
        log_path = os.path.join(self.tmpdir, "sensors.jsonl")
        fifo_path = os.path.join(self.tmpdir, "fake_accel.fifo")
        os.mkfifo(fifo_path)

        # Keep write end open in parent so open_node(O_RDONLY | O_NONBLOCK) never hits EOF
        # Open RDWR on FIFO to avoid blocking on open() before child opens it
        fifo_w = os.open(fifo_path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, fifo_w)

        driver = (
            f"import sys; sys.path.insert(0, {DECK_DIR!r}); "
            "import sensor_daemon as sd; "
            f"sd.LOCK = {lock_path!r}; "
            f"sd.OUT = {log_path!r}; "
            "sd.TICK_INTERVAL = 30.0; "
            f"sd.input_map = lambda: {{'bma2x2_accel': {fifo_path!r}}}; "
            "sd.main()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", driver],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait for init record to confirm main() has entered run_loop
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if os.path.isfile(log_path):
                    rows = _read_jsonl(log_path)
                    if any(r.get("type") == "init" for r in rows):
                        break
                time.sleep(0.02)
            else:
                self.fail("sensor_daemon did not emit init record in time")

            # Feed pending events well before the 30s tick interval
            os.write(fifo_w, _pack_ev(EV_ABS, ABS_X, 1000) + _pack_ev(EV_ABS, ABS_Z, 5))
            time.sleep(0.05)

            # Send SIGTERM during active loop
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, f"Expected exit 0, got {proc.returncode}: {err}")

            rows = _read_jsonl(log_path)
            ticks = [r for r in rows if r.get("type") == "sensor_tick"]
            self.assertEqual(len(ticks), 1, f"Expected 1 flushed sensor_tick, got {rows}")
            accel = ticks[0]["accel"]
            self.assertEqual(accel["n"], 2)
            self.assertEqual(accel["max_abs"], 1000)
            self.assertEqual(accel["last"], 5)
            self.assertEqual(accel["axes"]["0"], {"n": 1, "max_abs": 1000, "last": 1000})
            self.assertEqual(accel["axes"]["2"], {"n": 1, "max_abs": 5, "last": 5})

            # Lock must be released cleanly
            lf = sensor_daemon.acquire_lock(lock_path)
            self.assertIsNotNone(lf, "Lockfile was not released on SIGTERM shutdown")
            lf.close()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def test_inprocess_main_sigint_closes_writer_nodes_and_lock(self):
        """Verify in-process that SIGINT closes writer, input nodes, and lock in finally."""
        lock_path = os.path.join(self.tmpdir, "inproc.lock")
        log_path = os.path.join(self.tmpdir, "inproc.jsonl")
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        rf = os.fdopen(r_fd, "rb", buffering=0)

        real_writer = sensor_daemon.open_log_writer(path=log_path, max_bytes=1024 * 1024, backup_count=1)
        close_called = {"writer": False}
        orig_close = real_writer.close

        def tracked_close():
            close_called["writer"] = True
            return orig_close()

        real_writer.close = tracked_close

        def trigger_sigint():
            time.sleep(0.05)
            os.write(w_fd, _pack_ev(EV_ABS, ABS_X, -250))
            time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGINT)

        orig_lock = sensor_daemon.LOCK
        orig_out = sensor_daemon.OUT
        orig_tick = sensor_daemon.TICK_INTERVAL
        t = threading.Thread(target=trigger_sigint, daemon=True)
        try:
            sensor_daemon.LOCK = lock_path
            sensor_daemon.OUT = log_path
            sensor_daemon.TICK_INTERVAL = 30.0
            with mock.patch.object(sensor_daemon, "input_map", return_value={"test_accel": "/dev/null"}), \
                 mock.patch.object(sensor_daemon, "open_node", return_value=rf), \
                 mock.patch.object(sensor_daemon, "open_log_writer", return_value=real_writer):
                t.start()
                sensor_daemon.main()
            t.join(timeout=2.0)

            self.assertTrue(close_called["writer"], "writer.close() was not called in finally")
            self.assertTrue(rf.closed, "input node descriptor was not closed in finally")

            rows = _read_jsonl(log_path)
            ticks = [r for r in rows if r.get("type") == "sensor_tick"]
            self.assertEqual(len(ticks), 1)
            self.assertEqual(ticks[0]["accel"]["n"], 1)
            self.assertEqual(ticks[0]["accel"]["max_abs"], 250)
            self.assertEqual(ticks[0]["accel"]["last"], -250)
            self.assertEqual(ticks[0]["accel"]["axes"]["0"], {"n": 1, "max_abs": 250, "last": -250})

            lf = sensor_daemon.acquire_lock(lock_path)
            self.assertIsNotNone(lf)
            lf.close()
        finally:
            sensor_daemon.LOCK = orig_lock
            sensor_daemon.OUT = orig_out
            sensor_daemon.TICK_INTERVAL = orig_tick
            try:
                os.close(w_fd)
            except OSError:
                pass
            if not rf.closed:
                rf.close()


if __name__ == "__main__":
    unittest.main()
