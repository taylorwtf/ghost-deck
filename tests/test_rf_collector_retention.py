#!/usr/bin/env python3
"""Unit tests for rf_collector retention pruning, ts indexes, and passive WAL checkpointing."""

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

DAY = 86400


class _StopLoop(Exception):
    pass


class TestRfCollectorRetention(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_retention_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_db = rf_collector.DB
        self._orig_hist_t = dict(rf_collector.HIST_T)
        rf_collector.DB = self.db_path
        rf_collector.HIST_T.clear()
        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _index_names(self):
        return {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }

    def _create_lazy_lte_tables(self):
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER);
            CREATE TABLE IF NOT EXISTS sib1(ts REAL, pci INTEGER, earfcn INTEGER, data TEXT);
            CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT);
            CREATE TABLE IF NOT EXISTS paging(ts REAL, n INTEGER, recs INTEGER);
            CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL);
            """
        )
        self.db.commit()

    def test_db_init_creates_timestamp_indexes_and_wal_mode(self):
        mode = self.db.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        indexes = self._index_names()
        self.assertIn("idx_rssi_hist_ts", indexes)
        self.assertIn("idx_events_ts", indexes)
        self.assertIn("idx_cells_ts", indexes)

    def test_prune_db_removes_expired_rows_and_preserves_recent_and_operator_tables(self):
        self._create_lazy_lte_tables()
        now = 1_700_000_000.0

        # 7-day retention tables: expired (8d old) vs recent (6d old)
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:aa", now - 8 * DAY, -65.0))
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:aa", now - 6 * DAY, -60.0))

        self.db.execute("INSERT INTO cells VALUES(?, ?, ?)", (now - 8 * DAY, "sim0", "[]"))
        self.db.execute("INSERT INTO cells VALUES(?, ?, ?)", (now - 6 * DAY, "sim0", "[]"))

        self.db.execute("INSERT INTO phy VALUES(?, ?)", (now - 8 * DAY, -80))
        self.db.execute("INSERT INTO phy VALUES(?, ?)", (now - 6 * DAY, -75))

        self.db.execute("INSERT INTO sib1 VALUES(?, ?, ?, ?)", (now - 8 * DAY, 1, 100, "{}"))
        self.db.execute("INSERT INTO sib1 VALUES(?, ?, ?, ?)", (now - 6 * DAY, 2, 100, "{}"))

        self.db.execute("INSERT INTO mib VALUES(?, ?)", (now - 8 * DAY, "{}"))
        self.db.execute("INSERT INTO mib VALUES(?, ?)", (now - 6 * DAY, "{}"))

        self.db.execute("INSERT INTO paging VALUES(?, ?, ?)", (now - 8 * DAY, 1, 2))
        self.db.execute("INSERT INTO paging VALUES(?, ?, ?)", (now - 6 * DAY, 3, 4))

        # 30-day retention table (events): expired (31d old), mid-age (10d old), recent (1d old)
        self.db.execute("INSERT INTO events VALUES(?, ?, ?, ?)", (now - 31 * DAY, "wifi", "old", "a"))
        self.db.execute("INSERT INTO events VALUES(?, ?, ?, ?)", (now - 10 * DAY, "wifi", "mid", "b"))
        self.db.execute("INSERT INTO events VALUES(?, ?, ?, ?)", (now - 1 * DAY, "wifi", "new", "c"))

        # Operator-managed tables: very old rows (90d old) must never be pruned
        old_ts = now - 90 * DAY
        self.db.execute(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:ff", "Home", 6, 2437, -55, "WPA2", "Vendor", old_ts, old_ts),
        )
        self.db.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", old_ts))
        self.db.execute("INSERT INTO notes VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", "keep me"))
        self.db.execute("INSERT INTO ring_manifest VALUES(?, ?, ?, ?)", ("/tmp/a.pcap", 123, "abc", old_ts))
        self.db.commit()

        ok = rf_collector.prune_db(self.db, now)
        self.assertTrue(ok)

        for table in ("rssi_hist", "cells", "phy", "sib1", "mib", "paging"):
            rows = self.db.execute(f"SELECT ts FROM {table}").fetchall()
            self.assertEqual(len(rows), 1, f"expected 1 remaining row in {table}")
            self.assertAlmostEqual(rows[0][0], now - 6 * DAY)

        event_kinds = [
            row[0]
            for row in self.db.execute("SELECT kind FROM events ORDER BY ts").fetchall()
        ]
        self.assertEqual(event_kinds, ["mid", "new"])

        # Operator-managed tables remain untouched
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM watch").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 1)

        # Lazy LTE timestamp indexes were created
        indexes = self._index_names()
        for table in ("phy", "sib1", "mib", "paging"):
            self.assertIn(f"idx_{table}_ts", indexes)

    def test_prune_db_skips_missing_lte_tables(self):
        now = 1_700_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:11", now - 9 * DAY, -70.0))
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:11", now - 1 * DAY, -65.0))
        self.db.commit()

        # None of phy, sib1, mib, paging exist yet
        ok = rf_collector.prune_db(self.db, now)
        self.assertTrue(ok)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1)

        indexes = self._index_names()
        for table in ("phy", "sib1", "mib", "paging"):
            self.assertNotIn(f"idx_{table}_ts", indexes)

    def test_prune_db_runs_passive_wal_checkpoint(self):
        now = 1_700_000_000.0
        # Populate WAL with writes
        self.db.executemany(
            "INSERT INTO rssi_hist VALUES(?, ?, ?)",
            [("w:aa", now - 10 * DAY + i, -60.0) for i in range(200)],
        )
        self.db.commit()

        executed_sql = []

        class _ProxyDB:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                executed_sql.append(sql)
                return self._conn.execute(sql, *args)

            def commit(self):
                return self._conn.commit()

            def rollback(self):
                return self._conn.rollback()

        proxy = _ProxyDB(self.db)
        ok = rf_collector.prune_db(proxy, now)
        self.assertTrue(ok)
        self.assertIn("PRAGMA wal_checkpoint(PASSIVE)", executed_sql)

    def test_prune_db_handles_locked_database_without_crashing(self):
        now = 1_700_000_000.0

        class _LockedDB:
            def __init__(self):
                self.rolled_back = False

            def execute(self, sql, *args):
                raise sqlite3.OperationalError("database is locked")

            def rollback(self):
                self.rolled_back = True

        locked = _LockedDB()
        with mock.patch.object(rf_collector, "log") as mock_log:
            ok = rf_collector.prune_db(locked, now)

        self.assertFalse(ok)
        self.assertTrue(locked.rolled_back)
        mock_log.assert_called_once()
        self.assertIn("prune_db error:", mock_log.call_args[0][0])

    def test_wifi_poll_dumpsys_fallback_does_not_prune_rssi_hist(self):
        now = 1_700_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:old", now - 30 * DAY, -80.0))
        self.db.commit()

        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value="ERR unreachable"), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=[("aa:bb:cc:dd:ee:ff", 2437, -50, "Net")]), \
             mock.patch.object(rf_collector.time, "time", return_value=now):
            rf_collector.wifi_poll(self.db, {}, st)

        self.assertEqual(st.get("wifi"), "LIVE")
        self.assertEqual(st.get("wifi_src"), "dumpsys")
        # Old row must still be present because wifi_poll no longer prunes rssi_hist
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist WHERE key='w:old'").fetchone()[0], 1)

    def test_main_loop_respects_pruning_interval_across_st_resets(self):
        out_path = os.path.join(self.tmpdir, "deck_state.json")
        # Simulate 4 loop iterations using monotonic clock for interval gating:
        # iter 1: mono=10_000 (>= 3600) -> prunes, sets last_prune=10_000
        # iter 2: mono=10_015 (diff 15 < 3600) -> skips
        # iter 3: mono=13_599 (diff 3599 < 3600) -> skips
        # iter 4: mono=13_600 (diff 3600 >= 3600) -> prunes, sets last_prune=13_600
        mono_values = iter([
            10_000.0, 10_000.0,
            10_015.0,
            13_599.0,
            13_600.0, 13_600.0,
        ])
        wall_values = iter([
            1_700_010_000.0, 1_700_010_000.0, 1_700_010_001.0,
            1_700_010_015.0, 1_700_010_016.0,
            1_700_013_599.0, 1_700_013_600.0,
            1_700_013_600.0, 1_700_013_600.0, 1_700_013_601.0,
        ])
        sleep_calls = 0

        def _fake_sleep(_s):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 4:
                raise _StopLoop()

        prune_calls = []

        def _fake_prune(db, now):
            prune_calls.append(now)
            return True

        with mock.patch.object(rf_collector, "OUT", out_path), \
             mock.patch.object(rf_collector, "db_init", return_value=self.db), \
             mock.patch.object(rf_collector, "load_oui", return_value={}), \
             mock.patch.object(rf_collector, "ensure_socks_mount"), \
             mock.patch.object(rf_collector, "wpa", return_value="OK"), \
             mock.patch.object(rf_collector, "wifi_poll"), \
             mock.patch.object(rf_collector, "usb_poll"), \
             mock.patch.object(rf_collector, "lte_poll"), \
             mock.patch.object(rf_collector, "prune_db", side_effect=_fake_prune), \
             mock.patch.object(rf_collector.os.path, "exists", return_value=True), \
             mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: next(mono_values)), \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(wall_values)), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        self.assertEqual(prune_calls, [1_700_010_000.0, 1_700_013_600.0])

    def test_prune_db_deletes_multiple_tables_in_batches_and_drains_backlog(self):
        self._create_lazy_lte_tables()
        now = 1_700_000_000.0
        old_7d = now - 8 * DAY
        fresh_7d = now - 1 * DAY
        old_30d = now - 31 * DAY

        self.db.executemany(
            "INSERT INTO rssi_hist VALUES(?, ?, ?)",
            [(f"w:{i}", old_7d - i, -65.0) for i in range(12)]
            + [(f"w:fresh:{i}", fresh_7d + i, -55.0) for i in range(2)],
        )
        self.db.executemany(
            "INSERT INTO events VALUES(?, ?, ?, ?)",
            [(old_30d - i, "wifi", "old", f"e{i}") for i in range(9)]
            + [(fresh_7d + i, "wifi", "new", f"n{i}") for i in range(2)],
        )
        self.db.executemany(
            "INSERT INTO phy VALUES(?, ?)",
            [(old_7d - i, -80) for i in range(7)]
            + [(fresh_7d + i, -70) for i in range(1)],
        )
        self.db.commit()

        # Pass 1: batch_size=3, max_batches=2 -> at most 6 rows deleted per table
        ok1 = rf_collector.prune_db(self.db, now, batch_size=3, max_batches=2)
        self.assertTrue(ok1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 8)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 5)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 2)

        # Pass 2: drains remaining expired backlog across all tables
        ok2 = rf_collector.prune_db(self.db, now, batch_size=3, max_batches=2)
        self.assertTrue(ok2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)

    def test_prune_db_preserves_committed_batches_when_later_batch_locks(self):
        now = 1_700_000_000.0
        old_ts = now - 8 * DAY
        self.db.executemany(
            "INSERT INTO rssi_hist VALUES(?, ?, ?)",
            [(f"w:{i}", old_ts - i, -70.0) for i in range(10)],
        )
        self.db.commit()

        class _FlakyBatchDB:
            def __init__(self, conn):
                self._conn = conn
                self.delete_calls = 0
                self.commits = 0
                self.rollbacks = 0

            def execute(self, sql, *args):
                if sql.startswith("DELETE FROM "):
                    self.delete_calls += 1
                    if self.delete_calls == 3:
                        raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, *args)

            def commit(self):
                self.commits += 1
                return self._conn.commit()

            def rollback(self):
                self.rollbacks += 1
                return self._conn.rollback()

        flaky = _FlakyBatchDB(self.db)
        with mock.patch.object(rf_collector, "log") as mock_log:
            ok = rf_collector.prune_db(flaky, now, batch_size=3, max_batches=5)

        self.assertFalse(ok)
        self.assertEqual(flaky.rollbacks, 1)
        mock_log.assert_called_once()
        self.assertIn("prune_db error:", mock_log.call_args[0][0])
        # First two batches (6 rows) were committed and must remain deleted
        remaining = self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
        self.assertEqual(remaining, 4)

    def test_prune_db_preserves_committed_deletes_on_checkpoint_lock(self):
        now = 1_700_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:old", now - 8 * DAY, -70.0))
        self.db.commit()

        class _BusyCheckpointDB:
            def __init__(self, conn):
                self._conn = conn
                self.rollbacks = 0

            def execute(self, sql, *args):
                if "wal_checkpoint" in sql:
                    raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, *args)

            def commit(self):
                return self._conn.commit()

            def rollback(self):
                self.rollbacks += 1
                return self._conn.rollback()

        busy = _BusyCheckpointDB(self.db)
        with mock.patch.object(rf_collector, "log") as mock_log:
            ok = rf_collector.prune_db(busy, now, batch_size=10, max_batches=2)

        self.assertFalse(ok)
        mock_log.assert_called_once()
        self.assertIn("prune_db error:", mock_log.call_args[0][0])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 0)

    def test_prune_db_evicts_stale_hist_t_keys_and_keeps_recent(self):
        now = 1_700_000_000.0
        mono_now = 10_000.0
        rf_collector.HIST_T["w:stale"] = mono_now - rf_collector.HIST_T_TTL_S - 1.0
        rf_collector.HIST_T["w:exact"] = mono_now - rf_collector.HIST_T_TTL_S
        rf_collector.HIST_T["w:recent"] = mono_now - 30.0

        with mock.patch.object(rf_collector.time, "monotonic", return_value=mono_now):
            ok = rf_collector.prune_db(self.db, now)

        self.assertTrue(ok)
        self.assertNotIn("w:stale", rf_collector.HIST_T)
        self.assertNotIn("w:exact", rf_collector.HIST_T)
        self.assertIn("w:recent", rf_collector.HIST_T)


if __name__ == "__main__":
    unittest.main()
