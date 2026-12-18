#!/usr/bin/env python3
"""Regression tests for deck/rf_watchdog.py single-connection SQLite cycle handling."""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_watchdog  # noqa: E402


def _init_wal_db(db_path):
    conn = sqlite3.connect(db_path, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT PRIMARY KEY,
            ssid TEXT,
            chan INTEGER,
            mhz INTEGER,
            rssi INTEGER,
            cipher TEXT,
            vendor TEXT,
            first REAL,
            last REAL
        );
        CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL);
        """
    )
    conn.commit()
    conn.close()


class TestRfWatchdogSqliteCycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")

        _init_wal_db(self.db_path)

        self._orig_paths = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "WD_RESET": rf_watchdog.WD_RESET,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "_hb": rf_watchdog._hb,
        }
        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        for attr, val in self._orig_paths.items():
            setattr(rf_watchdog, attr, val)
        rf_watchdog.ALERT_T.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _seed_wifi_and_cell(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "TestNet", 6, 2437, -55, "WPA2", "TestVendor", now, now),
        )
        conn.commit()
        conn.close()

        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 123, "tac": 456, "earfcn": 5110, "t": now}]}, f)

    def _fetch_events(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            return conn.execute("SELECT src, kind, data FROM events ORDER BY rowid").fetchall()
        finally:
            conn.close()

    def test_single_cycle_persists_new_bssid_new_cell_and_cell_reconfig_without_lock_stall(self):
        self._seed_wifi_and_cell()
        old_fp = {"dl_bw": 50, "phich": "normal", "part_earfcn": 5110}
        new_fp = {"dl_bw": 100, "phich": "extended", "part_earfcn": 5230}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        base = {"bssids": {}, "ssid_bss": {}, "mib": old_fp}
        alerts = []
        stderr_buf = io.StringIO()

        t0 = time.monotonic()
        with mock.patch.object(rf_watchdog, "ha_push"), contextlib.redirect_stderr(stderr_buf):
            base, alerts = rf_watchdog.run_cycle(base, alerts)
        elapsed = time.monotonic() - t0

        # Previously blocked for 10s on nested db2 connection and failed silently.
        self.assertLess(elapsed, 2.0, f"Cycle stalled unexpectedly ({elapsed:.2f}s)")
        self.assertEqual(stderr_buf.getvalue(), "")

        events = self._fetch_events()
        kinds = [kind for _, kind, _ in events]
        self.assertIn("NEW_BSSID", kinds)
        self.assertIn("NEW_CELL", kinds)
        self.assertIn("CELL_RECONFIG", kinds)

        reconfig_rows = [data for src, kind, data in events if src == "watchdog" and kind == "CELL_RECONFIG"]
        self.assertEqual(len(reconfig_rows), 1)
        self.assertEqual(json.loads(reconfig_rows[0]), new_fp)

        # base["mib"] must advance to the new fingerprint and alert must be recorded.
        self.assertEqual(base["mib"], new_fp)
        alert_rules = [a["rule"] for a in alerts]
        self.assertIn("NEW_BSSID", alert_rules)
        self.assertIn("NEW_CELL", alert_rules)
        self.assertIn("CELL_RECONFIG", alert_rules)

        # Atomic JSON outputs should reflect the updated baseline and active LTE rule.
        with open(self.base_path, encoding="utf-8") as f:
            saved_base = json.load(f)
        self.assertEqual(saved_base["mib"], new_fp)

        with open(self.out_path, encoding="utf-8") as f:
            saved_out = json.load(f)
        self.assertIn("LTE:CELLWATCH_ACTIVE", saved_out["rules_active"])

        # WAL mode should remain active on the database.
        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode.lower(), "wal")

    def test_missing_mib_obs_is_quiet_and_preserves_earlier_inserts(self):
        self._seed_wifi_and_cell()
        self.assertFalse(os.path.exists(self.mib_obs_path))

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        stderr_buf = io.StringIO()

        with mock.patch.object(rf_watchdog, "ha_push"), contextlib.redirect_stderr(stderr_buf):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertEqual(stderr_buf.getvalue(), "")
        kinds = [kind for _, kind, _ in self._fetch_events()]
        self.assertIn("NEW_BSSID", kinds)
        self.assertIn("NEW_CELL", kinds)
        self.assertNotIn("CELL_RECONFIG", kinds)

    def test_corrupt_mib_obs_logs_to_stderr_without_rolling_back_earlier_inserts(self):
        self._seed_wifi_and_cell()
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            f.write("{invalid json")

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        stderr_buf = io.StringIO()

        with mock.patch.object(rf_watchdog, "ha_push"), contextlib.redirect_stderr(stderr_buf):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertIn("mib check error", stderr_buf.getvalue())
        kinds = [kind for _, kind, _ in self._fetch_events()]
        self.assertIn("NEW_BSSID", kinds)
        self.assertIn("NEW_CELL", kinds)

    def test_commit_failure_rolls_back_logs_error_and_closes_connection(self):
        self._seed_wifi_and_cell()
        real_conn = sqlite3.connect(self.db_path, timeout=15)

        class FailingCommitConn:
            def __init__(self, inner):
                self._inner = inner
                self.rolled_back = False
                self.closed = False

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def commit(self):
                raise sqlite3.OperationalError("database is locked")

            def rollback(self):
                self.rolled_back = True
                return self._inner.rollback()

            def close(self):
                self.closed = True
                return self._inner.close()

        wrapped = FailingCommitConn(real_conn)
        stderr_buf = io.StringIO()

        with mock.patch.object(rf_watchdog.sqlite3, "connect", return_value=wrapped), \
                mock.patch.object(rf_watchdog, "ha_push"), \
                contextlib.redirect_stderr(stderr_buf):
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [])

        self.assertTrue(wrapped.rolled_back, "db.rollback() must be called when commit fails")
        self.assertTrue(wrapped.closed, "db.close() must always run in finally")
        self.assertIn("db commit error", stderr_buf.getvalue())
        self.assertIn("database is locked", stderr_buf.getvalue())
        self.assertEqual(self._fetch_events(), [])

    def test_mib_insert_sqlite_error_is_logged_and_does_not_advance_baseline(self):
        self._seed_wifi_and_cell()
        old_fp = {"dl_bw": 50, "phich": "normal", "part_earfcn": 5110}
        new_fp = {"dl_bw": 100, "phich": "extended", "part_earfcn": 5230}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        real_conn = sqlite3.connect(self.db_path, timeout=15)

        class FailingMibInsertConn:
            def __init__(self, inner):
                self._inner = inner
                self.closed = False

            def execute(self, sql, *args, **kwargs):
                if args and len(args[0]) >= 3 and args[0][2] == "CELL_RECONFIG":
                    raise sqlite3.OperationalError("simulated mib write error")
                return self._inner.execute(sql, *args, **kwargs)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                self.closed = True
                return self._inner.close()

        wrapped = FailingMibInsertConn(real_conn)
        base = {"bssids": {}, "ssid_bss": {}, "mib": old_fp}
        stderr_buf = io.StringIO()

        with mock.patch.object(rf_watchdog.sqlite3, "connect", return_value=wrapped), \
                mock.patch.object(rf_watchdog, "ha_push"), \
                contextlib.redirect_stderr(stderr_buf):
            base, _ = rf_watchdog.run_cycle(base, [])

        self.assertTrue(wrapped.closed)
        self.assertEqual(base["mib"], old_fp, "base['mib'] must not advance when CELL_RECONFIG insert fails")
        self.assertIn("mib db error", stderr_buf.getvalue())
        self.assertIn("simulated mib write error", stderr_buf.getvalue())
        kinds = [kind for _, kind, _ in self._fetch_events()]
        self.assertIn("NEW_BSSID", kinds)
        self.assertIn("NEW_CELL", kinds)
        self.assertNotIn("CELL_RECONFIG", kinds)


if __name__ == "__main__":
    unittest.main()
