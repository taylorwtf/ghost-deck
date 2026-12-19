#!/usr/bin/env python3
"""Unit tests for rssi_hist retention pruning in deck/rf_collector.py."""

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

import rf_collector  # noqa: E402


class _StopLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after N iterations."""


class TestRfCollectorPruning(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_prune_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.oui_path = os.path.join(self.tmpdir, "oui.txt")
        with open(self.oui_path, "w", encoding="utf-8") as fh:
            fh.write("AA-BB-CC\t(hex)\tTestVendor\n")

        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        self._orig_oui = rf_collector.OUI
        self._orig_hist_t = dict(rf_collector.HIST_T)

        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.OUI = self.oui_path
        rf_collector.HIST_T.clear()

        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        rf_collector.OUI = self._orig_oui
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_schema_unchanged(self):
        cols = [(r[1], r[2]) for r in self.db.execute("PRAGMA table_info(rssi_hist)")]
        self.assertEqual(cols, [("key", "TEXT"), ("ts", "REAL"), ("v", "REAL")])

    def test_seven_day_cutoff_accuracy(self):
        now = 1_750_000_000.0
        cutoff = now - rf_collector.RETENTION_S
        rows = [
            ("w:old1", cutoff - 86400, -70.0),
            ("w:old2", cutoff - 0.001, -71.0),
            ("w:exact", cutoff, -65.0),
            ("w:recent", cutoff + 0.001, -64.0),
            ("w:now", now, -60.0),
        ]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", rows)
        self.db.commit()

        deleted = rf_collector.prune_rssi_hist(self.db, now)
        self.assertEqual(deleted, 2)

        remaining = [r[0] for r in self.db.execute("SELECT key FROM rssi_hist ORDER BY ts")]
        self.assertEqual(remaining, ["w:exact", "w:recent", "w:now"])

    def test_skips_pruning_before_clock_sync(self):
        rows = [
            ("w:a", 10.0, -70.0),
            ("w:b", 1000.0, -65.0),
        ]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", rows)
        self.db.commit()

        deleted = rf_collector.prune_rssi_hist(self.db, rf_collector.RETENTION_S - 1)
        self.assertEqual(deleted, 0)
        count = self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
        self.assertEqual(count, 2)

    def test_multi_batch_deletion_and_batch_cap(self):
        now = 1_750_000_000.0
        old_ts = now - rf_collector.RETENTION_S - 3600
        fresh_ts = now - 60

        expired = [(f"w:old:{i}", old_ts - i, -80.0) for i in range(25)]
        fresh = [(f"w:new:{i}", fresh_ts + i, -55.0) for i in range(4)]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", expired + fresh)
        self.db.commit()

        # First call capped at 3 batches * 5 rows = 15 rows deleted
        deleted_1 = rf_collector.prune_rssi_hist(self.db, now, batch_size=5, max_batches=3)
        self.assertEqual(deleted_1, 15)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 14)

        # Second call clears the remaining 10 expired rows
        deleted_2 = rf_collector.prune_rssi_hist(self.db, now, batch_size=5, max_batches=3)
        self.assertEqual(deleted_2, 10)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 4)

        # Third call is a no-op
        deleted_3 = rf_collector.prune_rssi_hist(self.db, now, batch_size=5, max_batches=3)
        self.assertEqual(deleted_3, 0)

    def test_wal_checkpoint_operational_error_is_caught(self):
        now = 1_750_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:old", now - rf_collector.RETENTION_S - 10, -70.0))
        self.db.commit()

        class _BusyCheckpointDB:
            def __init__(self, inner):
                self._inner = inner
                self.checkpoint_called = False

            def execute(self, sql, *args):
                if "wal_checkpoint" in sql:
                    self.checkpoint_called = True
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, *args)

            def commit(self):
                return self._inner.commit()

        wrapped = _BusyCheckpointDB(self.db)
        deleted = rf_collector.prune_rssi_hist(wrapped, now)
        self.assertEqual(deleted, 1)
        self.assertTrue(wrapped.checkpoint_called)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0)

    def test_wifi_poll_dumpsys_does_not_prune_directly(self):
        now = 1_750_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:expired", now - rf_collector.RETENTION_S - 100, -75.0))
        self.db.commit()

        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value="ERR unreachable"), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=[("aa:bb:cc:11:22:33", 2437, -62, "TestNet")]), \
             mock.patch.object(rf_collector.time, "time", return_value=now):
            rf_collector.wifi_poll(self.db, {"AABBCC": "TestVendor"}, st)

        # Dead pruning logic in wifi_poll must be gone; expired row still present until main() prunes
        remaining = self.db.execute("SELECT COUNT(*) FROM rssi_hist WHERE key='w:expired'").fetchone()[0]
        self.assertEqual(remaining, 1)
        self.assertEqual(st["wifi"], "LIVE")
        self.assertEqual(st["wifi_src"], "dumpsys")

    def _run_main_cycles(self, wpa_return, dumpsys_return, monotonic_values, now):
        """Run rf_collector.main() for len(monotonic_values)//2-ish cycles and return written deck_state.json."""
        self.db.close()

        mono_iter = iter(monotonic_values)
        cycles_done = 0
        max_cycles = 2

        def _fake_sleep(_sec):
            nonlocal cycles_done
            cycles_done += 1
            if cycles_done >= max_cycles:
                raise _StopLoop()

        def _fake_monotonic():
            return next(mono_iter)

        def _fake_wpa(cmd):
            if cmd == "SCAN_RESULTS":
                return wpa_return
            return "OK"

        with mock.patch.object(rf_collector, "ensure_socks_mount"), \
             mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_return), \
             mock.patch.object(rf_collector, "usb_poll", side_effect=lambda db, st: st.update({"rtl_sdr": "STANDBY_NOT_PRESENT", "sdcard": "STANDBY"})), \
             mock.patch.object(rf_collector, "lte_poll", side_effect=lambda db, st: st.update({"lte": "UNAVAILABLE", "lte_cells": []})), \
             mock.patch.object(rf_collector.os.path, "exists", return_value=True), \
             mock.patch.object(rf_collector.time, "time", return_value=now), \
             mock.patch.object(rf_collector.time, "monotonic", side_effect=_fake_monotonic), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        with open(self.out_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def test_main_prunes_on_wpa_ctrl_path_and_preserves_deck_state(self):
        now = 1_750_000_000.0
        # Pre-seed an existing wifi entry (so wifi_poll inserts into rssi_hist) and an expired rssi_hist row
        self.db.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:11:22:33", "CorpWiFi", 6, 2437, -60, "[WPA2]", "TestVendor", now - 120, now - 120),
        )
        self.db.execute(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            ("w:expired", now - rf_collector.RETENTION_S - 500, -80.0),
        )
        self.db.commit()

        scan_output = "bssid / frequency / signal level / flags / ssid\naa:bb:cc:11:22:33\t2437\t0\t-58\t[WPA2] CorpWiFi\n"
        # Cycle 1: monotonic=4000 (>= 3600) triggers prune, sets last_prune=4001.
        # Cycle 2: monotonic=4016 (diff 15 < 3600) skips prune.
        state = self._run_main_cycles(
            wpa_return=scan_output,
            dumpsys_return=[],
            monotonic_values=[4000.0, 4001.0, 4016.0],
            now=now,
        )

        conn = sqlite3.connect(self.db_path)
        try:
            keys = [r[0] for r in conn.execute("SELECT key FROM rssi_hist")]
        finally:
            conn.close()

        self.assertNotIn("w:expired", keys)
        self.assertIn("w:aa:bb:cc:11:22:33", keys)
        self.assertEqual(
            set(state.keys()),
            {"ts", "wifi", "wifi_networks", "wifi_5ghz_seen", "rtl_sdr", "sdcard", "lte", "lte_cells", "ble", "gnss"},
        )
        self.assertNotIn("cycles", state)

    def test_main_prunes_on_dumpsys_path_and_preserves_deck_state(self):
        now = 1_750_000_000.0
        self.db.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:44:55:66", "FallbackWiFi", 36, 5180, -65, "?", "TestVendor", now - 120, now - 120),
        )
        self.db.execute(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            ("w:expired", now - rf_collector.RETENTION_S - 500, -82.0),
        )
        self.db.commit()

        state = self._run_main_cycles(
            wpa_return="ERR no socket",
            dumpsys_return=[("aa:bb:cc:44:55:66", 5180, -63, "FallbackWiFi")],
            monotonic_values=[4000.0, 4001.0, 4016.0],
            now=now,
        )

        conn = sqlite3.connect(self.db_path)
        try:
            keys = [r[0] for r in conn.execute("SELECT key FROM rssi_hist")]
        finally:
            conn.close()

        self.assertNotIn("w:expired", keys)
        self.assertIn("w:aa:bb:cc:44:55:66", keys)
        self.assertEqual(
            set(state.keys()),
            {"ts", "wifi", "wifi_networks", "wifi_src", "rtl_sdr", "sdcard", "lte", "lte_cells", "ble", "gnss"},
        )
        self.assertEqual(state["wifi_src"], "dumpsys")
        self.assertNotIn("cycles", state)

    def test_db_init_creates_composite_and_ts_indexes_on_new_and_existing_db(self):
        indexes = {
            r[0]
            for r in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='rssi_hist'"
            ).fetchall()
        }
        self.assertIn("idx_rssi_hist_ts", indexes)
        self.assertIn("idx_rssi_hist_key_ts", indexes)

        # Simulate an existing database that only had idx_rssi_hist_ts
        legacy_path = os.path.join(self.tmpdir, "legacy_rf.db")
        legacy = sqlite3.connect(legacy_path)
        legacy.executescript(
            """
            CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
            CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
            INSERT INTO rssi_hist VALUES('w:aa:bb', 1750000000.0, -60.0);
            """
        )
        legacy.commit()
        legacy.close()

        prev_db = rf_collector.DB
        rf_collector.DB = legacy_path
        try:
            migrated = rf_collector.db_init()
            try:
                migrated_indexes = {
                    r[0]
                    for r in migrated.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='rssi_hist'"
                    ).fetchall()
                }
                self.assertIn("idx_rssi_hist_ts", migrated_indexes)
                self.assertIn("idx_rssi_hist_key_ts", migrated_indexes)
                self.assertEqual(
                    migrated.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1
                )
            finally:
                migrated.close()
        finally:
            rf_collector.DB = prev_db

    def test_explain_query_plan_uses_composite_and_ts_indexes(self):
        now = 1_750_000_000.0
        rows = [
            (f"w:aa:bb:cc:00:{i % 10:02x}", now - i * 60, -50.0 - (i % 30))
            for i in range(200)
        ]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", rows)
        self.db.commit()

        def plan_text(sql, params=()):
            return "\n".join(
                str(r[3])
                for r in self.db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
            )

        # Per-contact queries (deck/deck_server.py:L2620, L2627, L2646)
        self.assertIn(
            "SEARCH rssi_hist USING INDEX idx_rssi_hist_key_ts",
            plan_text(
                "SELECT ts,v FROM rssi_hist WHERE key=? ORDER BY ts DESC LIMIT 720",
                ("w:aa:bb:cc:00:01",),
            ),
        )
        self.assertIn(
            "SEARCH rssi_hist USING INDEX idx_rssi_hist_key_ts",
            plan_text(
                "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>?",
                ("w:aa:bb:cc:00:01", now - 7 * 86400),
            ),
        )
        self.assertIn(
            "SEARCH rssi_hist USING INDEX idx_rssi_hist_key_ts",
            plan_text(
                "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>=? ORDER BY ts",
                ("w:aa:bb:cc:00:01", now - 2400),
            ),
        )

        # GROUP BY key queries (deck/deck_server.py:L836, L1881, L2643)
        self.assertIn(
            "SCAN rssi_hist USING COVERING INDEX idx_rssi_hist_key_ts",
            plan_text("SELECT key,COUNT(*) FROM rssi_hist GROUP BY key"),
        )
        self.assertIn(
            "SCAN rssi_hist USING COVERING INDEX idx_rssi_hist_key_ts",
            plan_text("SELECT key,MIN(ts) FROM rssi_hist GROUP BY key"),
        )
        self.assertIn(
            "SCAN rssi_hist USING COVERING INDEX idx_rssi_hist_key_ts",
            plan_text(
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)"
            ),
        )

        # Timestamp-range queries keep using idx_rssi_hist_ts (deck/deck_server.py:L1838, L2655)
        self.assertIn(
            "idx_rssi_hist_ts",
            plan_text("SELECT key,ts,v FROM rssi_hist WHERE ts>=?", (now - 86400,)),
        )
        self.assertIn(
            "idx_rssi_hist_ts",
            plan_text(
                "SELECT COUNT(DISTINCT key) FROM rssi_hist WHERE ts>?", (now - 3600,)
            ),
        )

    def test_prune_db_delegates_rssi_hist_to_batched_prune_rssi_hist(self):
        now = 1_750_000_000.0
        old_ts = now - rf_collector.RETENTION_S - 3600
        fresh_ts = now - 60

        expired = [(f"w:old:{i}", old_ts - i, -80.0) for i in range(25)]
        fresh = [(f"w:new:{i}", fresh_ts + i, -55.0) for i in range(3)]
        self.db.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", expired + fresh)
        self.db.commit()

        with mock.patch.object(rf_collector, "PRUNE_BATCH", 5), \
             mock.patch.object(rf_collector, "PRUNE_MAX_BATCHES", 3), \
             mock.patch.object(
                 rf_collector, "prune_rssi_hist", wraps=rf_collector.prune_rssi_hist
             ) as spy_prune:
            # First prune_db deletes 3 * 5 = 15 expired rows, leaving 10 expired + 3 fresh = 13
            self.assertTrue(rf_collector.prune_db(self.db, now))
            spy_prune.assert_called_once_with(self.db, now)
            self.assertEqual(
                self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 13
            )

            # Second prune_db clears remaining 10 expired rows, leaving 3 fresh
            self.assertTrue(rf_collector.prune_db(self.db, now))
            self.assertEqual(spy_prune.call_count, 2)
            self.assertEqual(
                self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 3
            )

    def test_prune_db_evicts_expired_hist_t_keys_and_preserves_active(self):
        now = 1_750_000_000.0
        cutoff = now - rf_collector.RETENTION_S

        for i in range(5000):
            rf_collector.HIST_T[f"w:expired:{i}"] = cutoff - 1 - i
        rf_collector.HIST_T["w:exact"] = cutoff
        rf_collector.HIST_T["w:active"] = now - 3600
        rf_collector.HIST_T["w:recent"] = now - 10

        self.assertTrue(rf_collector.prune_db(self.db, now))

        self.assertEqual(
            set(rf_collector.HIST_T.keys()),
            {"w:exact", "w:active", "w:recent"},
        )
        # Recent key (<60s) remains throttled by hist_add()
        rf_collector.hist_add(self.db, "w:recent", -50.0, now)
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM rssi_hist WHERE key='w:recent'"
            ).fetchone()[0],
            0,
        )

    def test_prune_db_does_not_evict_hist_t_before_clock_sync(self):
        rf_collector.HIST_T["w:early1"] = 10.0
        rf_collector.HIST_T["w:early2"] = 100.0

        self.assertTrue(rf_collector.prune_db(self.db, rf_collector.RETENTION_S - 1))
        self.assertEqual(set(rf_collector.HIST_T.keys()), {"w:early1", "w:early2"})


if __name__ == "__main__":
    unittest.main()
