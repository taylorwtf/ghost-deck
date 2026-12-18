#!/usr/bin/env python3
"""Unit tests for rf_collector retention pruning, rssi_hist indexes, and HIST_T eviction."""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import rf_collector  # noqa: E402


SAMPLE_WPA_SCAN = "\n".join([
    "bssid / frequency / signal level / flags / ssid",
    "aa:bb:cc:dd:ee:01\t2437\t0\t-55\t[WPA2-PSK-CCMP][ESS]\tTestNet",
    "aa:bb:cc:dd:ee:02\t5180\t0\t-62\t[WPA2-PSK-CCMP][ESS]\tTestNet5G",
])

SAMPLE_DUMPSYS_ROWS = [
    ("aa:bb:cc:dd:ee:01", 2437, -55, "TestNet"),
    ("aa:bb:cc:dd:ee:02", 5180, -62, "TestNet5G"),
]


class TestRfCollectorRetentionAndIndexes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        if hasattr(rf_collector, "_LAST_HIST_MAINT_MONO"):
            rf_collector._LAST_HIST_MAINT_MONO = None

    def tearDown(self):
        rf_collector.DB = self._orig_db
        rf_collector.HIST_T.clear()
        if hasattr(rf_collector, "_LAST_HIST_MAINT_MONO"):
            rf_collector._LAST_HIST_MAINT_MONO = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _seed_rssi_hist(self, db, now, old_count=100, recent_count=10):
        old_ts = now - 14 * 86400
        recent_ts = now - 3600
        for i in range(old_count):
            db.execute(
                "INSERT INTO rssi_hist VALUES(?,?,?)",
                (f"w:aa:bb:cc:dd:00:{i:02x}", old_ts - i, -70.0),
            )
        for i in range(recent_count):
            db.execute(
                "INSERT INTO rssi_hist VALUES(?,?,?)",
                (f"w:aa:bb:cc:dd:11:{i:02x}", recent_ts - i, -60.0),
            )
        db.commit()

    def test_db_init_creates_rssi_hist_indexes_fresh_and_existing(self):
        # 1. Fresh DB
        db = rf_collector.db_init()
        try:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

            idx_rows = {
                name: sql
                for name, sql in db.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='rssi_hist'"
                ).fetchall()
            }
            self.assertIn("idx_rssi_hist_key_ts", idx_rows)
            self.assertIn("idx_rssi_hist_ts", idx_rows)

            key_ts_cols = [
                r[2] for r in db.execute("PRAGMA index_info('idx_rssi_hist_key_ts')").fetchall()
            ]
            ts_cols = [
                r[2] for r in db.execute("PRAGMA index_info('idx_rssi_hist_ts')").fetchall()
            ]
            self.assertEqual(key_ts_cols, ["key", "ts"])
            self.assertEqual(ts_cols, ["ts"])
        finally:
            db.close()

        # 2. Pre-existing DB without indexes (legacy tablet DB) + idempotency
        legacy_path = os.path.join(self.tmpdir, "legacy_rf.db")
        raw = sqlite3.connect(legacy_path)
        raw.execute("CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL)")
        raw.execute("INSERT INTO rssi_hist VALUES('w:11:22:33:44:55:66', 1700000000.0, -65.0)")
        raw.commit()
        raw.close()

        rf_collector.DB = legacy_path
        db2 = rf_collector.db_init()
        try:
            idx_names = {
                r[0]
                for r in db2.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='rssi_hist'"
                ).fetchall()
            }
            self.assertIn("idx_rssi_hist_key_ts", idx_names)
            self.assertIn("idx_rssi_hist_ts", idx_names)
            self.assertEqual(db2.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1)
        finally:
            db2.close()

        # Running db_init() again must be idempotent
        db3 = rf_collector.db_init()
        try:
            self.assertEqual(db3.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1)
        finally:
            db3.close()

    def test_primary_wpa_ctrl_path_prunes_expired_rows(self):
        """Reproduces the original audit failure: 100 rows aged 14 days on primary wpa_ctrl path."""
        db = rf_collector.db_init()
        try:
            now = 1_800_000_000.0
            self._seed_rssi_hist(db, now, old_count=100, recent_count=5)

            with mock.patch.object(rf_collector, "wpa", return_value=SAMPLE_WPA_SCAN), \
                 mock.patch.object(rf_collector.time, "time", return_value=now), \
                 mock.patch.object(rf_collector.time, "monotonic", return_value=1000.0):
                st = {"ts": "2026-12-17T00:00:00+0000"}
                rf_collector.wifi_poll(db, {}, st)

            self.assertEqual(st.get("wifi"), "LIVE")
            old_left = db.execute(
                "SELECT COUNT(*) FROM rssi_hist WHERE ts < ?", (now - 7 * 86400,)
            ).fetchone()[0]
            recent_left = db.execute(
                "SELECT COUNT(*) FROM rssi_hist WHERE ts >= ?", (now - 7 * 86400,)
            ).fetchone()[0]
            self.assertEqual(old_left, 0)
            self.assertGreaterEqual(recent_left, 5)
        finally:
            db.close()

    def test_fallback_dumpsys_path_prunes_expired_rows_without_cycles_key(self):
        db = rf_collector.db_init()
        try:
            now = 1_800_000_000.0
            self._seed_rssi_hist(db, now, old_count=20, recent_count=4)

            with mock.patch.object(rf_collector, "wpa", return_value="ERR disconnected"), \
                 mock.patch.object(rf_collector, "dumpsys_bss", return_value=SAMPLE_DUMPSYS_ROWS), \
                 mock.patch.object(rf_collector.time, "time", return_value=now), \
                 mock.patch.object(rf_collector.time, "monotonic", return_value=1000.0):
                st = {"ts": "2026-12-17T00:00:00+0000"}
                rf_collector.wifi_poll(db, {}, st)

            self.assertEqual(st.get("wifi_src"), "dumpsys")
            old_left = db.execute(
                "SELECT COUNT(*) FROM rssi_hist WHERE ts < ?", (now - 7 * 86400,)
            ).fetchone()[0]
            recent_left = db.execute(
                "SELECT COUNT(*) FROM rssi_hist WHERE ts >= ?", (now - 7 * 86400,)
            ).fetchone()[0]
            self.assertEqual(old_left, 0)
            self.assertGreaterEqual(recent_left, 4)
        finally:
            db.close()

    def test_monotonic_interval_gating_on_primary_and_fallback_paths(self):
        db = rf_collector.db_init()
        try:
            now = 1_800_000_000.0
            mono = [500.0]

            with mock.patch.object(rf_collector, "wpa", return_value=SAMPLE_WPA_SCAN), \
                 mock.patch.object(rf_collector.time, "time", side_effect=lambda: now), \
                 mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: mono[0]):
                # First poll runs maintenance and establishes monotonic baseline
                self._seed_rssi_hist(db, now, old_count=5, recent_count=2)
                rf_collector.wifi_poll(db, {}, {"ts": "t0"})
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM rssi_hist WHERE ts < ?", (now - 7 * 86400,)).fetchone()[0],
                    0,
                )

                # Insert expired rows; advance monotonic by less than the prune interval
                self._seed_rssi_hist(db, now, old_count=7, recent_count=0)
                mono[0] += rf_collector.HIST_PRUNE_INTERVAL_S - 10.0
                # Even with fresh st (like main() does every cycle), pruning must be skipped
                rf_collector.wifi_poll(db, {}, {"ts": "t1"})
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM rssi_hist WHERE ts < ?", (now - 7 * 86400,)).fetchone()[0],
                    7,
                )

                # Also verify fallback path skips pruning before interval elapses
                with mock.patch.object(rf_collector, "wpa", return_value="ERR down"), \
                     mock.patch.object(rf_collector, "dumpsys_bss", return_value=SAMPLE_DUMPSYS_ROWS):
                    rf_collector.wifi_poll(db, {}, {"ts": "t2"})
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM rssi_hist WHERE ts < ?", (now - 7 * 86400,)).fetchone()[0],
                    7,
                )

                # Advance monotonic past the interval; pruning runs again
                mono[0] += 10.0
                rf_collector.wifi_poll(db, {}, {"ts": "t3"})
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM rssi_hist WHERE ts < ?", (now - 7 * 86400,)).fetchone()[0],
                    0,
                )
        finally:
            db.close()

    def test_hist_t_evicts_stale_keys_and_keeps_active_keys(self):
        db = rf_collector.db_init()
        try:
            now = 1_800_000_000.0
            rf_collector.HIST_T["w:stale:1"] = now - (rf_collector.HIST_T_TTL_S + 300)
            rf_collector.HIST_T["w:stale:2"] = now - (rf_collector.HIST_T_TTL_S + 86400)
            rf_collector.HIST_T["w:active:1"] = now - 600
            rf_collector.HIST_T["w:active:2"] = now - (rf_collector.HIST_T_TTL_S - 60)

            with mock.patch.object(rf_collector, "wpa", return_value=SAMPLE_WPA_SCAN), \
                 mock.patch.object(rf_collector.time, "time", return_value=now), \
                 mock.patch.object(rf_collector.time, "monotonic", return_value=1000.0):
                rf_collector.wifi_poll(db, {}, {"ts": "t0"})

            self.assertNotIn("w:stale:1", rf_collector.HIST_T)
            self.assertNotIn("w:stale:2", rf_collector.HIST_T)
            self.assertIn("w:active:1", rf_collector.HIST_T)
            self.assertIn("w:active:2", rf_collector.HIST_T)

            # Between intervals, newly stale keys are not evicted until the interval elapses
            rf_collector.HIST_T["w:stale:3"] = now - (rf_collector.HIST_T_TTL_S + 10)
            with mock.patch.object(rf_collector, "wpa", return_value="ERR down"), \
                 mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]), \
                 mock.patch.object(rf_collector.time, "time", return_value=now), \
                 mock.patch.object(rf_collector.time, "monotonic", return_value=1000.0 + 60.0):
                rf_collector.wifi_poll(db, {}, {"ts": "t1"})
            self.assertIn("w:stale:3", rf_collector.HIST_T)

            # Once the interval elapses, even the standby path runs maintenance and evicts it
            with mock.patch.object(rf_collector, "wpa", return_value="ERR down"), \
                 mock.patch.object(rf_collector, "dumpsys_bss", return_value=[]), \
                 mock.patch.object(rf_collector.time, "time", return_value=now), \
                 mock.patch.object(rf_collector.time, "monotonic", return_value=1000.0 + rf_collector.HIST_PRUNE_INTERVAL_S):
                rf_collector.wifi_poll(db, {}, {"ts": "t2"})
            self.assertNotIn("w:stale:3", rf_collector.HIST_T)
        finally:
            db.close()

    def test_explain_query_plan_uses_indexes_for_all_seven_deck_server_endpoints(self):
        db = rf_collector.db_init()
        try:
            now = 1_800_000_000.0
            db.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "TestNet", 6, 2437, -55, "WPA2", "Vendor", now - 3600, now),
            )
            for i in range(50):
                db.execute(
                    "INSERT INTO rssi_hist VALUES(?,?,?)",
                    (f"w:aa:bb:cc:dd:ee:{i % 5:02x}", now - i * 120, -60.0 - (i % 10)),
                )
            db.commit()

            queries = {
                "heat": (
                    "SELECT r.ts, w.chan, r.key FROM rssi_hist r "
                    "JOIN wifi w ON w.bssid = substr(r.key, 3) WHERE r.ts > ?",
                    (now - 6 * 3600,),
                ),
                "atlas": (
                    "SELECT key, COUNT(*) FROM rssi_hist GROUP BY key",
                    (),
                ),
                "insights_bundle_window": (
                    "SELECT key, ts, v FROM rssi_hist WHERE ts >= ?",
                    (now - 86400,),
                ),
                "insights_bundle_min": (
                    "SELECT key, MIN(ts) FROM rssi_hist GROUP BY key",
                    (),
                ),
                "field_bundle": (
                    "SELECT key, ts, v FROM rssi_hist WHERE ts >= ?",
                    (now - 86400,),
                ),
                "contact_api_recent": (
                    "SELECT ts, v FROM rssi_hist WHERE key = ? ORDER BY ts DESC LIMIT 720",
                    ("w:aa:bb:cc:dd:ee:01",),
                ),
                "contact_api_7d": (
                    "SELECT ts, v FROM rssi_hist WHERE key = ? AND ts > ?",
                    ("w:aa:bb:cc:dd:ee:01", now - 7 * 86400),
                ),
                "hists_api_keys": (
                    "SELECT key FROM (SELECT key, MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)",
                    (),
                ),
                "hists_api_series": (
                    "SELECT ts, v FROM rssi_hist WHERE key = ? AND ts >= ? ORDER BY ts",
                    ("w:aa:bb:cc:dd:ee:01", now - 2400),
                ),
                "meta_api_presence_1h": (
                    "SELECT COUNT(DISTINCT key) FROM rssi_hist WHERE ts > ?",
                    (now - 3600,),
                ),
                "meta_api_hist_rows": (
                    "SELECT COUNT(*) FROM rssi_hist",
                    (),
                ),
            }

            for label, (sql, params) in queries.items():
                plan_rows = db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
                plan_text = " | ".join(str(r[-1]) for r in plan_rows)
                uses_idx = (
                    "idx_rssi_hist_key_ts" in plan_text
                    or "idx_rssi_hist_ts" in plan_text
                )
                self.assertTrue(
                    uses_idx,
                    f"Expected rssi_hist index in query plan for {label}, got: {plan_text}",
                )
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
