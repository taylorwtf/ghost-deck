#!/usr/bin/env python3
"""Unit tests for deck_supervisor.py daemon manifest and JSONL log rotation in modem_log.py and gnss_log.py."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_supervisor  # noqa: E402
import gnss_log  # noqa: E402
import modem_log  # noqa: E402
from state_io import RotatingJsonlWriter  # noqa: E402


class TestSupervisionAndRotation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_sup_rot_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_deck_supervisor_daemons_include_all_rf_and_telemetry_daemons(self):
        expected = {
            "/root/deck/deck_server.py",
            "/root/deck/rf_collector.py",
            "/root/deck/lte/lte_watch.py",
            "/root/deck/lte_decode.py",
            "/root/deck/rf_watchdog.py",
            "/root/deck/usb_pull.py",
            "/root/deck/modem_log.py",
            "/root/deck/gnss_log.py",
        }
        self.assertTrue(expected.issubset(set(deck_supervisor.DAEMONS)), deck_supervisor.DAEMONS)

    def test_modem_and_gnss_log_caps_configured_to_10mb_and_1_backup(self):
        self.assertEqual(modem_log.MAX_LOG_BYTES, 10 * 1024 * 1024)
        self.assertEqual(modem_log.LOG_BACKUPS, 1)
        self.assertEqual(gnss_log.MAX_LOG_BYTES, 10 * 1024 * 1024)
        self.assertEqual(gnss_log.LOG_BACKUPS, 1)

    def _assert_valid_jsonl(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines() if ln.strip()]
        self.assertGreater(len(lines), 0, f"Expected non-empty JSONL at {path}")
        return [json.loads(ln) for ln in lines]

    def test_rotating_jsonl_writer_rotates_and_bounds_files(self):
        log_path = os.path.join(self.tmpdir, "test.jsonl")
        cap = 512
        with RotatingJsonlWriter(log_path, max_bytes=cap, backup_count=1) as w:
            for i in range(40):
                w.write_record({"seq": i, "payload": "x" * 40})

        backup_1 = log_path + ".1"
        backup_2 = log_path + ".2"
        self.assertTrue(os.path.isfile(log_path))
        self.assertTrue(os.path.isfile(backup_1))
        self.assertFalse(os.path.exists(backup_2))

        self.assertLessEqual(os.path.getsize(log_path), cap)
        self.assertLessEqual(os.path.getsize(backup_1), cap)

        active_rows = self._assert_valid_jsonl(log_path)
        backup_rows = self._assert_valid_jsonl(backup_1)
        self.assertEqual(active_rows[-1]["seq"], 39)
        self.assertLess(backup_rows[-1]["seq"], active_rows[0]["seq"])

    def test_modem_log_emit_rotates_and_keeps_valid_jsonl(self):
        log_path = os.path.join(self.tmpdir, "modem.jsonl")
        cap = 400
        writer = modem_log.open_log_writer(path=log_path, max_bytes=cap, backup_count=1)
        try:
            for i in range(25):
                modem_log.emit(writer, {"type": "snapshot", "seq": i, "note": "m" * 30})
        finally:
            writer.close()

        self.assertTrue(os.path.isfile(log_path))
        self.assertTrue(os.path.isfile(log_path + ".1"))
        self.assertLessEqual(os.path.getsize(log_path), cap)
        self.assertLessEqual(os.path.getsize(log_path + ".1"), cap)
        rows = self._assert_valid_jsonl(log_path)
        self._assert_valid_jsonl(log_path + ".1")
        self.assertEqual(rows[-1]["seq"], 24)

    def test_gnss_log_emit_rotates_and_keeps_valid_jsonl(self):
        log_path = os.path.join(self.tmpdir, "gnss.jsonl")
        cap = 400
        writer = gnss_log.open_log_writer(path=log_path, max_bytes=cap, backup_count=1)
        try:
            for i in range(25):
                gnss_log.emit(writer, {"type": "nofix", "fix": 0, "seq": i, "src": "dumpsys_location"})
        finally:
            writer.close()

        self.assertTrue(os.path.isfile(log_path))
        self.assertTrue(os.path.isfile(log_path + ".1"))
        self.assertLessEqual(os.path.getsize(log_path), cap)
        self.assertLessEqual(os.path.getsize(log_path + ".1"), cap)
        rows = self._assert_valid_jsonl(log_path)
        self._assert_valid_jsonl(log_path + ".1")
        self.assertEqual(rows[-1]["seq"], 24)

    def test_rotating_jsonl_writer_file_lock_serializes_concurrent_writers(self):
        log_path = os.path.join(self.tmpdir, "locked.jsonl")

        def write_rows(start):
            writer = RotatingJsonlWriter(
                log_path, max_bytes=1024 * 1024, backup_count=0,
                keep_open=False, file_lock=True, lock_timeout=2,
            )
            for seq in range(start, start + 10):
                writer.write_record({"seq": seq})

        threads = [threading.Thread(target=write_rows, args=(start,)) for start in (0, 10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        rows = self._assert_valid_jsonl(log_path)
        self.assertEqual(len(rows), 20)
        self.assertEqual({row["seq"] for row in rows}, set(range(20)))


if __name__ == "__main__":
    unittest.main()
