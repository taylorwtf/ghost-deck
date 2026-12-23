import json
import os
import select
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import sensor_daemon


def _pack_ev(typ, code, val, sec=0, usec=0):
    return sensor_daemon.EVT.pack(sec, usec, typ, code, val)


class _StopLoop(Exception):
    pass


class TestSensorDaemonBlocking(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="sensor_daemon_blocking_")
        self.out_path = os.path.join(self.tmpdir, "sensors.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_jsonl(self):
        if not os.path.exists(self.out_path):
            return []
        with open(self.out_path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_idle_blocks_indefinitely_and_suppresses_zero_count_writes(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        f_acc = os.fdopen(r_fd, "rb", buffering=0)
        writer = sensor_daemon.open_log_writer(path=self.out_path)
        seen_timeouts = []
        real_select = select.select

        def _spy_select(rlist, wlist, xlist, timeout=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                # Idle: must block with timeout=None
                self.assertIsNone(timeout)
                # Inject an EV_SYN (typ=0) event that must not increment counts or trigger writes
                os.write(w_fd, _pack_ev(0, 0, 0))
                return real_select(rlist, wlist, xlist, 1.0)
            # Still zero counts -> must remain timeout=None
            self.assertIsNone(timeout)
            raise _StopLoop()

        try:
            with mock.patch.object(sensor_daemon.select, "select", side_effect=_spy_select):
                with self.assertRaises(_StopLoop):
                    sensor_daemon.run_sensor_loop({"accel": f_acc}, writer, window_s=0.05)
            self.assertEqual(seen_timeouts, [None, None])
            self.assertEqual(self._read_jsonl(), [])
        finally:
            writer.close()
            f_acc.close()
            os.close(w_fd)

    def test_events_aggregate_within_window_emit_once_then_return_to_idle_block(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        f_acc = os.fdopen(r_fd, "rb", buffering=0)
        writer = sensor_daemon.open_log_writer(path=self.out_path)
        seen_timeouts = []
        real_select = select.select
        stage = {"n": 0}

        def _spy_select(rlist, wlist, xlist, timeout=None):
            seen_timeouts.append(timeout)
            stage["n"] += 1
            if stage["n"] == 1:
                self.assertIsNone(timeout)
                os.write(w_fd, _pack_ev(3, 0, -12))
                return real_select(rlist, wlist, xlist, 1.0)
            if stage["n"] == 2:
                # Inside aggregation window: bounded timeout <= window_s
                self.assertIsNotNone(timeout)
                self.assertGreaterEqual(timeout, 0.0)
                self.assertLessEqual(timeout, 0.12)
                os.write(w_fd, _pack_ev(3, 0, 25))
                return real_select(rlist, wlist, xlist, 1.0)
            if timeout is None:
                # Returned to idle after emitting tick
                raise _StopLoop()
            return real_select(rlist, wlist, xlist, timeout)

        try:
            with mock.patch.object(sensor_daemon.select, "select", side_effect=_spy_select):
                with self.assertRaises(_StopLoop):
                    sensor_daemon.run_sensor_loop({"accel": f_acc}, writer, window_s=0.1)

            recs = self._read_jsonl()
            self.assertEqual(len(recs), 1)
            rec = recs[0]
            self.assertEqual(rec["type"], "sensor_tick")
            self.assertIn("ts", rec)
            self.assertEqual(rec["accel"], {"n": 2, "max_abs": 25.0, "last": 25})
            # First and last select calls were idle blocking (timeout=None)
            self.assertIsNone(seen_timeouts[0])
            self.assertIsNone(seen_timeouts[-1])
        finally:
            writer.close()
            f_acc.close()
            os.close(w_fd)


if __name__ == "__main__":
    unittest.main()
