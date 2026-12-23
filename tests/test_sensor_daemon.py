#!/usr/bin/env python3
"""Unit tests for deck/sensor_daemon.py non-blocking evdev reads."""

import errno
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import sensor_daemon  # noqa: E402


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
