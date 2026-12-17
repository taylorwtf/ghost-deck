#!/usr/bin/env python3
"""Unit tests for deck/gnss_log.py backoff, deduplication, atomic status, rotation, and field_prov compatibility."""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import gnss_log  # noqa: E402

SAMPLE_FIX_DUMPSYS = """\
Location Manager Service:
  Last Known Locations:
    gps: Location[gps provider=gps lat=37.7749 lon=-122.4194 alt=12.5 speed=0.5 accuracy=4.2 time=2026-12-17 10:00:00]
  Last Known Locations Coarse Intervals:
    gps: Location[gps lat=37.77 lon=-122.42]
"""

SAMPLE_NOFIX_DUMPSYS = """\
Location Manager Service:
  Last Known Locations:
  Last Known Locations Coarse Intervals:
"""


class TestGnssLog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="gnss_log_test_")
        self.out_path = os.path.join(self.tmpdir, "gnss.jsonl")
        self.last_path = os.path.join(self.tmpdir, "gnss_last.json")
        self.rfdb_path = os.path.join(self.tmpdir, "rf.db")

        self._orig_out = gnss_log.OUT
        self._orig_last = gnss_log.LAST_STATUS
        self._orig_rfdb = gnss_log.RFDB
        self._orig_max = gnss_log.MAX_LOG_BYTES

        gnss_log.OUT = self.out_path
        gnss_log.LAST_STATUS = self.last_path
        gnss_log.RFDB = self.rfdb_path

    def tearDown(self):
        gnss_log.OUT = self._orig_out
        gnss_log.LAST_STATUS = self._orig_last
        gnss_log.RFDB = self._orig_rfdb
        gnss_log.MAX_LOG_BYTES = self._orig_max
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_jsonl(self, path=None):
        p = self.out_path if path is None else path
        with open(p, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_constants_and_stepped_backoff_progression(self):
        self.assertEqual(gnss_log.CADENCE_S, 10)
        self.assertEqual(gnss_log.NOFIX_BACKOFF_S, (10, 30, 60, 300))
        self.assertEqual(gnss_log.MAX_LOG_BYTES, 512 * 1024)

        self.assertEqual(gnss_log.backoff_interval(0), 10)
        self.assertEqual(gnss_log.backoff_interval(1), 10)
        self.assertEqual(gnss_log.backoff_interval(2), 30)
        self.assertEqual(gnss_log.backoff_interval(3), 60)
        self.assertEqual(gnss_log.backoff_interval(4), 300)
        self.assertEqual(gnss_log.backoff_interval(5), 300)
        self.assertEqual(gnss_log.backoff_interval(100), 300)

    def test_stepped_backoff_and_immediate_reset_on_fix(self):
        state = gnss_log.make_state()
        fh = open(self.out_path, "a", encoding="utf-8")
        try:
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_NOFIX_DUMPSYS):
                t = 1000.0
                sleeps = []
                for _ in range(5):
                    fh, s = gnss_log.run_cycle(fh, state, now=t)
                    sleeps.append(s)
                    t += s
                self.assertEqual(sleeps, [10, 30, 60, 300, 300])
                self.assertEqual(state["nofix_streak"], 5)

            # Fix immediately resets backoff to 10s
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_FIX_DUMPSYS):
                fh, s = gnss_log.run_cycle(fh, state, now=t)
                self.assertEqual(s, 10)
                self.assertEqual(state["nofix_streak"], 0)
                self.assertEqual(state["last_state"], "fix")

                # Unchanged fix within 60s keepalive still keeps 10s cadence
                fh, s = gnss_log.run_cycle(fh, state, now=t + 10)
                self.assertEqual(s, 10)
                self.assertEqual(state["nofix_streak"], 0)
        finally:
            fh.close()

        # Verify rf.db received the fix row
        conn = sqlite3.connect(self.rfdb_path)
        try:
            rows = conn.execute("SELECT lat, lon, alt, sats, cn0 FROM gnss").fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0][0], 37.7749)
        self.assertAlmostEqual(rows[0][1], -122.4194)
        self.assertAlmostEqual(rows[0][2], 12.5)
        self.assertIsNone(rows[0][3])
        self.assertIsNone(rows[0][4])

    def test_nofix_heartbeat_deduplication_and_transition(self):
        state = gnss_log.make_state()
        fh = open(self.out_path, "a", encoding="utf-8")
        try:
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_NOFIX_DUMPSYS):
                # t=0: initial nofix -> emits (transition None -> nofix), backoff=10
                fh, s1 = gnss_log.run_cycle(fh, state, now=1000.0)
                self.assertEqual(s1, 10)
                # t=10: backoff=30, hb=60, elapsed=10 -> suppressed
                fh, s2 = gnss_log.run_cycle(fh, state, now=1010.0)
                self.assertEqual(s2, 30)
                # t=40: backoff=60, hb=60, elapsed=40 -> suppressed
                fh, s3 = gnss_log.run_cycle(fh, state, now=1040.0)
                self.assertEqual(s3, 60)
                # t=100: backoff=300, hb=300, elapsed=100 -> suppressed
                fh, s4 = gnss_log.run_cycle(fh, state, now=1100.0)
                self.assertEqual(s4, 300)
                # t=400: backoff=300, hb=300, elapsed=400 >= 300 -> emits!
                fh, s5 = gnss_log.run_cycle(fh, state, now=1400.0)
                self.assertEqual(s5, 300)
                # t=550: elapsed=150 < 300 -> suppressed
                fh, s6 = gnss_log.run_cycle(fh, state, now=1550.0)
                self.assertEqual(s6, 300)
                # t=700: elapsed=300 >= 300 -> emits!
                fh, s7 = gnss_log.run_cycle(fh, state, now=1700.0)
                self.assertEqual(s7, 300)

            # Fix occurs at t=710
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_FIX_DUMPSYS):
                fh, _ = gnss_log.run_cycle(fh, state, now=1710.0)

            # Transition from fix -> nofix at t=720 must emit immediately even though elapsed < 60
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_NOFIX_DUMPSYS):
                fh, s8 = gnss_log.run_cycle(fh, state, now=1720.0)
                self.assertEqual(s8, 10)
        finally:
            fh.close()

        recs = self._read_jsonl()
        types_ts = [(r["type"], r["fix"], r["ts"]) for r in recs]
        self.assertEqual(
            types_ts,
            [
                ("nofix", 0, 1000.0),
                ("nofix", 0, 1400.0),
                ("nofix", 0, 1700.0),
                ("fix", 1, 1710.0),
                ("nofix", 0, 1720.0),
            ],
        )

    def test_atomic_gnss_last_json_writes_and_oserror_handling(self):
        state = gnss_log.make_state()
        fh = open(self.out_path, "a", encoding="utf-8")
        try:
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_NOFIX_DUMPSYS):
                fh, _ = gnss_log.run_cycle(fh, state, now=2000.0)
                # Second cycle deduplicates gnss.jsonl, but still updates gnss_last.json
                fh, _ = gnss_log.run_cycle(fh, state, now=2010.0)

            self.assertFalse(os.path.exists(self.last_path + ".tmp"))
            with open(self.last_path, "r", encoding="utf-8") as lf:
                status = json.load(lf)
            self.assertEqual(status["type"], "nofix")
            self.assertEqual(status["fix"], 0)
            self.assertEqual(status["src"], "dumpsys_location")
            self.assertEqual(status["ts"], 2010.0)
            self.assertEqual(status["nofix_streak"], 2)
            self.assertEqual(status["backoff_s"], 30)

            # Verify OSError on gnss_last.json write is caught, logged once, and does not crash
            buf = io.StringIO()
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_NOFIX_DUMPSYS), \
                 mock.patch.object(gnss_log, "write_last_status", side_effect=OSError("disk full")), \
                 mock.patch("sys.stdout", buf):
                fh, s1 = gnss_log.run_cycle(fh, state, now=2040.0)
                fh, s2 = gnss_log.run_cycle(fh, state, now=2100.0)
            self.assertEqual(s1, 60)
            self.assertEqual(s2, 300)
            self.assertTrue(state["last_status_err_logged"])
            self.assertEqual(buf.getvalue().count("last status write error"), 1)

            # Recovery clears the error-logged flag
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_FIX_DUMPSYS):
                fh, _ = gnss_log.run_cycle(fh, state, now=2110.0)
            self.assertFalse(state["last_status_err_logged"])
            with open(self.last_path, "r", encoding="utf-8") as lf:
                status = json.load(lf)
            self.assertEqual(status["type"], "fix")
            self.assertEqual(status["fix"], 1)
            self.assertEqual(status["nofix_streak"], 0)
            self.assertEqual(status["backoff_s"], 10)
        finally:
            fh.close()

    def test_log_rotation_at_byte_cap_and_open_reader_safety(self):
        gnss_log.MAX_LOG_BYTES = 200
        fh = open(self.out_path, "a", encoding="utf-8")
        try:
            # Write 3 records (3 * 69 = 207 bytes >= 200) so the next maybe_rotate triggers rotation
            for i in range(3):
                fh = gnss_log.maybe_rotate(fh)
                gnss_log.emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location", "ts": 3000.0 + i})

            # Keep an open reader simulating deck_server.field_prov() mid-read
            reader = open(self.out_path, "r", encoding="utf-8")
            try:
                self.assertGreaterEqual(os.path.getsize(self.out_path), 200)
                fh = gnss_log.maybe_rotate(fh)
                gnss_log.emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location", "ts": 3100.0})

                # Open reader still reads the pre-rotation inode cleanly
                old_lines = [json.loads(ln) for ln in reader if ln.strip()]
                self.assertGreaterEqual(len(old_lines), 3)
            finally:
                reader.close()
        finally:
            fh.close()

        rotated_path = self.out_path + ".1"
        self.assertTrue(os.path.exists(rotated_path))
        new_recs = self._read_jsonl(self.out_path)
        old_recs = self._read_jsonl(rotated_path)
        self.assertEqual(len(new_recs), 1)
        self.assertEqual(new_recs[0]["ts"], 3100.0)
        self.assertGreaterEqual(len(old_recs), 3)
        self.assertLess(os.path.getsize(self.out_path), 200)

    def test_maybe_rotate_recreates_externally_deleted_file(self):
        fh = open(self.out_path, "a", encoding="utf-8")
        try:
            gnss_log.emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location", "ts": 4000.0})
            os.unlink(self.out_path)
            self.assertFalse(os.path.exists(self.out_path))

            fh = gnss_log.maybe_rotate(fh)
            gnss_log.emit(fh, {"type": "nofix", "fix": 0, "src": "dumpsys_location", "ts": 4010.0})
        finally:
            fh.close()

        self.assertTrue(os.path.exists(self.out_path))
        recs = self._read_jsonl()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["ts"], 4010.0)

    def test_field_prov_parsing_compatibility(self):
        state = gnss_log.make_state()
        fh = open(self.out_path, "a", encoding="utf-8")
        try:
            gnss_log.emit(fh, {"type": "init", "pid": 123, "cadence_s": 10, "source": "dumpsys_location", "ts": 5000.0})
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_FIX_DUMPSYS):
                fh, _ = gnss_log.run_cycle(fh, state, now=5010.0)
            with mock.patch.object(gnss_log, "dumpsys_location", return_value=SAMPLE_NOFIX_DUMPSYS):
                fh, _ = gnss_log.run_cycle(fh, state, now=5020.0)
                fh, _ = gnss_log.run_cycle(fh, state, now=5420.0)
        finally:
            fh.close()

        real_open = open

        def patched_open(path, *args, **kwargs):
            if path == "/data/local/gnss.jsonl":
                return real_open(self.out_path, *args, **kwargs)
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=patched_open):
            res = deck_server.field_prov()

        self.assertEqual(res["fix_n"], 1)
        # init (fix falsy) + 2 emitted nofix lines = 3
        self.assertEqual(res["nofix_n"], 3)
        self.assertEqual(res["streak"], 2)
        self.assertEqual(res["last_fix_ts"], 5010.0)


if __name__ == "__main__":
    unittest.main()
