#!/usr/bin/env python3
"""Offline unit tests for deck/sensor_daemon.py."""

import errno
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import sensor_daemon  # noqa: E402


class _StopLoop(Exception):
    pass


class TestReadEv(unittest.TestCase):
    def test_empty_nonblocking_pipe_returns_none(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        reader = os.fdopen(r_fd, "rb", buffering=0)
        try:
            self.assertIsNone(sensor_daemon.read_ev(reader))
        finally:
            reader.close()
            os.close(w_fd)

    def test_short_buffer_and_eof_return_none(self):
        self.assertIsNone(sensor_daemon.read_ev(io.BytesIO(b"")))
        self.assertIsNone(sensor_daemon.read_ev(io.BytesIO(b"\x01" * 23)))

    def test_valid_24_byte_evt_payload(self):
        payload = sensor_daemon.EVT.pack(1700000000, 123456, 3, 1, -42)
        self.assertEqual(len(payload), 24)
        self.assertEqual(sensor_daemon.read_ev(io.BytesIO(payload)), (3, 1, -42))

    def test_nonblocking_pipe_with_payload_then_eagain(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        reader = os.fdopen(r_fd, "rb", buffering=0)
        try:
            payload = sensor_daemon.EVT.pack(10, 20, 1, 116, 1)
            os.write(w_fd, payload)
            self.assertEqual(sensor_daemon.read_ev(reader), (1, 116, 1))
            self.assertIsNone(sensor_daemon.read_ev(reader))
        finally:
            reader.close()
            os.close(w_fd)

    def test_blocking_io_error_returns_none(self):
        stream = mock.Mock()
        stream.read.side_effect = BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        self.assertIsNone(sensor_daemon.read_ev(stream))

    def test_other_os_error_propagates(self):
        stream = mock.Mock()
        stream.read.side_effect = OSError(errno.ENODEV, "No such device")
        with self.assertRaises(OSError) as ctx:
            sensor_daemon.read_ev(stream)
        self.assertEqual(ctx.exception.errno, errno.ENODEV)


class TestSensorDaemonMain(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_sensor_daemon_test_")
        self.lock_path = os.path.join(self.tmpdir, "sensor_daemon.lock")
        self.out_path = os.path.join(self.tmpdir, "sensors.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_jsonl(self):
        with open(self.out_path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_init_logs_device_paths_and_ticks_survive_backward_wall_clock_jump(self):
        r_acc, w_acc = os.pipe()
        r_als, w_als = os.pipe()
        os.set_blocking(r_acc, False)
        os.set_blocking(r_als, False)

        # Write one accel event before the first poll; leave light pipe empty (EAGAIN).
        os.write(w_acc, sensor_daemon.EVT.pack(1, 0, 3, 0, -250))

        pipe_by_path = {
            "/dev/input/event3": os.fdopen(r_acc, "rb", buffering=0),
            "/dev/input/event5": os.fdopen(r_als, "rb", buffering=0),
        }

        # Monotonic timeline:
        #   baseline init: 0.10 (verifies first tick emits even when monotonic() < 1.0)
        #   iter 1: 0.10 -> emits tick 1 (baseline was -0.90, diff == 1.0)
        #   iter 2: 0.60 -> diff 0.50 < 1.0, no tick
        #   iter 3: 1.15 -> diff 1.05 >= 1.0, emits tick 2 despite backward wall clock jump
        #   iter 4: 1.40 -> diff 0.25 < 1.0, no tick
        #   iter 5: 2.20 -> diff 1.05 >= 1.0, emits tick 3
        mono_values = iter([0.10, 0.10, 0.60, 1.15, 1.40, 2.20])
        # Wall-clock values: init, tick 1, tick 2 (jumped backward by 3600s!), tick 3
        wall_values = iter([1700005000.0, 1700005000.1, 1700001401.1, 1700001402.2])

        sleep_calls = 0

        def fake_sleep(dt):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 2:
                # Inject a light sensor event before iter 3
                os.write(w_als, sensor_daemon.EVT.pack(2, 0, 3, 5, 77))
            if sleep_calls >= 5:
                raise _StopLoop()

        try:
            with (
                mock.patch.object(sensor_daemon, "LOCK", self.lock_path),
                mock.patch.object(sensor_daemon, "OUT", self.out_path),
                mock.patch.object(
                    sensor_daemon,
                    "input_map",
                    return_value={
                        "bma2x2-accel": "/dev/input/event3",
                        "stk3x1x-light": "/dev/input/event5",
                    },
                ),
                mock.patch.object(
                    sensor_daemon,
                    "open_node",
                    side_effect=lambda path: pipe_by_path[path],
                ),
                mock.patch.object(sensor_daemon.time, "monotonic", side_effect=lambda: next(mono_values)),
                mock.patch.object(sensor_daemon.time, "time", side_effect=lambda: next(wall_values)),
                mock.patch.object(sensor_daemon.time, "sleep", side_effect=fake_sleep),
            ):
                with self.assertRaises(_StopLoop):
                    sensor_daemon.main()
        finally:
            os.close(w_acc)
            os.close(w_als)

        rows = self._read_jsonl()
        self.assertEqual(len(rows), 4)

        init_rec = rows[0]
        self.assertEqual(init_rec["type"], "init")
        self.assertEqual(
            init_rec["nodes"],
            {"accel": "/dev/input/event3", "light": "/dev/input/event5"},
        )
        for path in init_rec["nodes"].values():
            self.assertIsInstance(path, str)
            self.assertTrue(path.startswith("/dev/input/event"))

        ticks = rows[1:]
        self.assertEqual([t["type"] for t in ticks], ["sensor_tick", "sensor_tick", "sensor_tick"])
        # Wall-clock ts preserved even across backward jump
        self.assertEqual([t["ts"] for t in ticks], [1700005000.1, 1700001401.1, 1700001402.2])

        # Tick 1 captured the initial accel event; light was idle (EAGAIN)
        self.assertEqual(ticks[0]["accel"], {"n": 1, "max_abs": 250.0, "last": -250})
        self.assertEqual(ticks[0]["light"], {"n": 0, "max_abs": 0.0, "last": None})

        # Tick 2 emitted after backward wall-clock jump and captured the light event
        self.assertEqual(ticks[1]["accel"], {"n": 0, "max_abs": 0.0, "last": -250})
        self.assertEqual(ticks[1]["light"], {"n": 1, "max_abs": 77.0, "last": 77})

        # Tick 3 emitted on next 1-second monotonic boundary with idle counters reset
        self.assertEqual(ticks[2]["accel"], {"n": 0, "max_abs": 0.0, "last": -250})
        self.assertEqual(ticks[2]["light"], {"n": 0, "max_abs": 0.0, "last": 77})


class TestSensorDaemonReadEv(unittest.TestCase):
    def _make_nonblocking_pipe(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        rf = os.fdopen(r_fd, "rb", buffering=0)
        self.addCleanup(rf.close)
        wf = os.fdopen(w_fd, "wb", buffering=0)
        self.addCleanup(wf.close)
        return rf, wf

    def test_empty_nonblocking_pipe_returns_none(self):
        rf, _wf = self._make_nonblocking_pipe()
        # Unbuffered O_NONBLOCK FileIO.read(24) returns None when empty;
        # read_ev() must return None instead of raising TypeError.
        self.assertIsNone(sensor_daemon.read_ev(rf))

    def test_short_read_returns_none(self):
        rf, wf = self._make_nonblocking_pipe()
        wf.write(b"\x01" * 10)
        self.assertIsNone(sensor_daemon.read_ev(rf))
        # Pipe is now drained; subsequent empty read still returns None.
        self.assertIsNone(sensor_daemon.read_ev(rf))

    def test_valid_24_byte_evt_packet_unpacks_and_drains(self):
        rf, wf = self._make_nonblocking_pipe()
        pkt = sensor_daemon.EVT.pack(1700000000, 123456, 3, 1, -42)
        self.assertEqual(len(pkt), 24)
        wf.write(pkt)

        self.assertEqual(sensor_daemon.read_ev(rf), (3, 1, -42))
        self.assertIsNone(sensor_daemon.read_ev(rf))

    def test_eof_returns_none(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.close(w_fd)
        with os.fdopen(r_fd, "rb", buffering=0) as rf:
            self.assertIsNone(sensor_daemon.read_ev(rf))

    def test_blocking_io_error_returns_none(self):
        class _WouldBlockReader:
            def read(self, _n):
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

        self.assertIsNone(sensor_daemon.read_ev(_WouldBlockReader()))

    def test_non_blocking_os_error_is_not_masked(self):
        class _EnodevReader:
            def read(self, _n):
                raise OSError(errno.ENODEV, "No such device")

        with self.assertRaises(OSError) as ctx:
            sensor_daemon.read_ev(_EnodevReader())
        self.assertEqual(ctx.exception.errno, errno.ENODEV)

    def test_open_node_nonblocking_fifo_empty_and_packet(self):
        with tempfile.TemporaryDirectory(prefix="sensor_daemon_fifo_") as tmpdir:
            fifo_path = os.path.join(tmpdir, "event0")
            os.mkfifo(fifo_path, 0o600)
            rf = sensor_daemon.open_node(fifo_path)
            self.addCleanup(rf.close)
            w_fd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
            wf = os.fdopen(w_fd, "wb", buffering=0)
            self.addCleanup(wf.close)

            self.assertIsNone(sensor_daemon.read_ev(rf))
            pkt = sensor_daemon.EVT.pack(1700000001, 500, 1, 116, 1)
            wf.write(pkt)
            self.assertEqual(sensor_daemon.read_ev(rf), (1, 116, 1))
            self.assertIsNone(sensor_daemon.read_ev(rf))


if __name__ == "__main__":
    unittest.main()
