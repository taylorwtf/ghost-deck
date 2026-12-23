import json
import os
import select
import shutil
import struct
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

import talk_ptt


def _pack_ev(typ, code, val, sec=0, usec=0):
    return talk_ptt.EVT.pack(sec, usec, typ, code, val)


class _StopLoop(Exception):
    pass


class TestTalkPttBlocking(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="talk_ptt_blocking_")
        self.orig = {
            "LOCK": talk_ptt.LOCK,
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "GAP": talk_ptt.GAP,
            "MAX_DUR": talk_ptt.MAX_DUR,
            "TINYCAP": talk_ptt.TINYCAP,
        }
        talk_ptt.LOCK = os.path.join(self.tmpdir, "talk_ptt.lock")
        talk_ptt.ALSA_LOCK = os.path.join(self.tmpdir, "alsa.lock")
        talk_ptt.TALK_DIR = os.path.join(self.tmpdir, "talk")
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
        talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
        talk_ptt.stop_rec(time.time(), "test-reset")

    def tearDown(self):
        talk_ptt.stop_rec(time.time(), "test-cleanup")
        for k, v in self.orig.items():
            setattr(talk_ptt, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_jsonl(self, path):
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_idle_blocks_without_timeout_and_wakes_on_ts_press_release(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        f_ts = os.fdopen(r_fd, "rb", buffering=0)
        seen_timeouts = []
        real_select = select.select

        def _spy_select(rlist, wlist, xlist, timeout=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                # Idle: must block with timeout=None; inject press from background
                self.assertIsNone(timeout)
                def _send_press():
                    time.sleep(0.02)
                    os.write(w_fd, _pack_ev(talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 42))
                threading.Thread(target=_send_press, daemon=True).start()
                return real_select(rlist, wlist, xlist, 2.0)
            if len(seen_timeouts) == 2:
                # Active touchscreen: timeout should be close to MAX_DUR
                self.assertIsNotNone(timeout)
                self.assertGreater(timeout, talk_ptt.MAX_DUR - 2.0)
                self.assertLessEqual(timeout, talk_ptt.MAX_DUR)
                os.write(w_fd, _pack_ev(talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, -1))
                return real_select(rlist, wlist, xlist, 2.0)
            # Back to idle: must block with timeout=None again
            self.assertIsNone(timeout)
            raise _StopLoop()

        fake_proc = mock.MagicMock()
        try:
            with mock.patch.object(talk_ptt.subprocess, "Popen", return_value=fake_proc) as m_popen, \
                 mock.patch.object(talk_ptt.select, "select", side_effect=_spy_select):
                with self.assertRaises(_StopLoop):
                    talk_ptt.run_event_loop({talk_ptt.TS_NODE: f_ts})
            self.assertEqual(m_popen.call_count, 1)
            self.assertFalse(talk_ptt.active)
            recs = self._read_jsonl(talk_ptt.TALK_JSONL)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["why"], "ts-up")
        finally:
            f_ts.close()
            os.close(w_fd)

    def test_fp_gap_timeout_enforced_accurately(self):
        talk_ptt.GAP = 0.08
        talk_ptt.MAX_DUR = 5.0
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        f_fp = os.fdopen(r_fd, "rb", buffering=0)
        seen_timeouts = []
        real_select = select.select

        def _spy_select(rlist, wlist, xlist, timeout=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                self.assertIsNone(timeout)
                os.write(w_fd, _pack_ev(1, 100, 1))
                return real_select(rlist, wlist, xlist, 1.0)
            if timeout is None:
                raise _StopLoop()
            self.assertLessEqual(timeout, talk_ptt.GAP + 0.01)
            return real_select(rlist, wlist, xlist, timeout)

        fake_proc = mock.MagicMock()
        try:
            t0 = time.monotonic()
            with mock.patch.object(talk_ptt.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(talk_ptt.select, "select", side_effect=_spy_select):
                with self.assertRaises(_StopLoop):
                    talk_ptt.run_event_loop({talk_ptt.FP_NODE: f_fp})
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.06)
            self.assertLess(elapsed, 1.0)
            self.assertFalse(talk_ptt.active)
            recs = self._read_jsonl(talk_ptt.TALK_JSONL)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["why"], "fp-gap")
        finally:
            f_fp.close()
            os.close(w_fd)

    def test_max_dur_timeout_enforced_while_ts_held(self):
        talk_ptt.GAP = 1.5
        talk_ptt.MAX_DUR = 0.08
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        f_ts = os.fdopen(r_fd, "rb", buffering=0)
        seen_timeouts = []
        real_select = select.select

        def _spy_select(rlist, wlist, xlist, timeout=None):
            seen_timeouts.append(timeout)
            if len(seen_timeouts) == 1:
                self.assertIsNone(timeout)
                os.write(w_fd, _pack_ev(talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 7))
                return real_select(rlist, wlist, xlist, 1.0)
            if timeout is None:
                raise _StopLoop()
            self.assertLessEqual(timeout, talk_ptt.MAX_DUR + 0.01)
            return real_select(rlist, wlist, xlist, timeout)

        fake_proc = mock.MagicMock()
        try:
            with mock.patch.object(talk_ptt.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(talk_ptt.select, "select", side_effect=_spy_select):
                with self.assertRaises(_StopLoop):
                    talk_ptt.run_event_loop({talk_ptt.TS_NODE: f_ts})
            self.assertFalse(talk_ptt.active)
            recs = self._read_jsonl(talk_ptt.TALK_JSONL)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["why"], "max-dur")
        finally:
            f_ts.close()
            os.close(w_fd)

    def test_main_exits_cleanly_when_nodes_empty(self):
        with mock.patch.object(talk_ptt, "open_node", side_effect=OSError("no dev")), \
             mock.patch.object(talk_ptt, "run_event_loop") as m_loop:
            talk_ptt.main()
        m_loop.assert_not_called()
        recs = self._read_jsonl(talk_ptt.TALK_JSONL)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["type"], "init")
        self.assertEqual(recs[0]["nodes"], [])


if __name__ == "__main__":
    unittest.main()
