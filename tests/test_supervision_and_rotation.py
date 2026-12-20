#!/usr/bin/env python3
"""Unit tests for deck_supervisor.py daemon manifest and JSONL log rotation in modem_log.py and gnss_log.py."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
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

    def test_rotating_jsonl_writer_keep_open_reopens_after_external_rotation(self):
        log_path = os.path.join(self.tmpdir, "shared_alerts.jsonl")
        cap = 220
        writer_a = RotatingJsonlWriter(
            log_path, max_bytes=cap, backup_count=2, keep_open=True, file_lock=True
        )
        writer_b = RotatingJsonlWriter(
            log_path, max_bytes=cap, backup_count=2, keep_open=False, file_lock=True
        )
        try:
            writer_a.write_record({"source": "rf_watchdog", "seq": 1, "pad": "a" * 80})
            orig_ino = os.stat(log_path).st_ino

            # Writer B appends until rotation replaces log_path with a new inode.
            for seq in range(2, 8):
                writer_b.write_record({"source": "talk_ptt", "seq": seq, "pad": "b" * 80})

            new_ino = os.stat(log_path).st_ino
            self.assertNotEqual(orig_ino, new_ino)

            # Writer A still holds its old fd; inode check must reopen the new log_path.
            writer_a.write_record({"source": "rf_watchdog", "seq": 999, "pad": "z" * 20})
        finally:
            writer_a.close()

        active_rows = self._assert_valid_jsonl(log_path)
        self.assertTrue(any(r.get("seq") == 999 for r in active_rows), active_rows)
        backup_rows = self._assert_valid_jsonl(log_path + ".1")
        self.assertFalse(any(r.get("seq") == 999 for r in backup_rows), backup_rows)

    def test_rotating_jsonl_writer_multiprocess_concurrent_writes_and_rotation(self):
        log_path = os.path.join(self.tmpdir, "concurrent_alerts.jsonl")
        cap = 512
        worker_code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from state_io import RotatingJsonlWriter; "
            "w = RotatingJsonlWriter(sys.argv[2], max_bytes=int(sys.argv[3]), "
            "backup_count=2, keep_open=(sys.argv[4] == '1'), file_lock=True, lock_timeout=5.0)\n"
            "try:\n"
            "    for i in range(40):\n"
            "        w.write_record({'source': sys.argv[5], 'seq': i, 'pad': 'x' * 35})\n"
            "finally:\n"
            "    w.close()\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, DECK_DIR, log_path, str(cap), "1", "rf_watchdog"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ),
            subprocess.Popen(
                [sys.executable, "-c", worker_code, DECK_DIR, log_path, str(cap), "0", "talk_ptt"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ),
            subprocess.Popen(
                [sys.executable, "-c", worker_code, DECK_DIR, log_path, str(cap), "1", "rf_watchdog_2"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ),
        ]
        for proc in procs:
            _, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))

        self.assertTrue(os.path.isfile(log_path))
        self.assertTrue(os.path.isfile(log_path + ".1"))
        self.assertLessEqual(os.path.getsize(log_path), cap)
        self.assertLessEqual(os.path.getsize(log_path + ".1"), cap)

        all_rows = []
        for candidate in (log_path, log_path + ".1", log_path + ".2"):
            if os.path.isfile(candidate):
                all_rows.extend(self._assert_valid_jsonl(candidate))
        self.assertGreater(len(all_rows), 0)
        for row in all_rows:
            self.assertIn(row["source"], ("rf_watchdog", "talk_ptt", "rf_watchdog_2"))

    def test_rotating_jsonl_writer_lock_timeout_raises_when_held_by_other_process(self):
        log_path = os.path.join(self.tmpdir, "locked_alerts.jsonl")
        lock_path = log_path + ".lock"
        holder_code = (
            "import fcntl, sys, time; "
            "f = open(sys.argv[1], 'a+'); "
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
            "print('LOCKED', flush=True); "
            "time.sleep(2.0)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code, lock_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = proc.stdout.readline().strip()
            self.assertEqual(ready, "LOCKED")
            writer = RotatingJsonlWriter(
                log_path, max_bytes=1024, backup_count=1, keep_open=False, file_lock=True, lock_timeout=0.05
            )
            with self.assertRaises(TimeoutError):
                writer.write_record({"source": "rf_watchdog", "rule": "TEST"})
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
