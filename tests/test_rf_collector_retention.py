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
        rf_collector.DB = self.db_path
        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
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
        self.assertIn("idx_gnss_ts", indexes)
        self.assertIn("idx_wifi_last", indexes)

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

        self.db.execute("INSERT INTO gnss VALUES(?, ?, ?, ?, ?, ?)", (now - 8 * DAY, 37.7, -122.4, 10.0, 8, 35.0))
        self.db.execute("INSERT INTO gnss VALUES(?, ?, ?, ?, ?, ?)", (now - 6 * DAY, 37.8, -122.5, 12.0, 9, 36.0))

        # 30-day retention tables (events, wifi by last, ring_manifest by ts)
        self.db.execute("INSERT INTO events VALUES(?, ?, ?, ?)", (now - 31 * DAY, "wifi", "old", "a"))
        self.db.execute("INSERT INTO events VALUES(?, ?, ?, ?)", (now - 10 * DAY, "wifi", "mid", "b"))
        self.db.execute("INSERT INTO events VALUES(?, ?, ?, ?)", (now - 1 * DAY, "wifi", "new", "c"))

        self.db.execute(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "OldAP", 6, 2437, -75, "WPA2", "Vendor", now - 90 * DAY, now - 31 * DAY),
        )
        self.db.execute(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:02", "ActiveAP", 6, 2437, -55, "WPA2", "Vendor", now - 90 * DAY, now - 5 * DAY),
        )

        self.db.execute("INSERT INTO ring_manifest VALUES(?, ?, ?, ?)", ("/tmp/old.pcap", 123, "abc", now - 31 * DAY))
        self.db.execute("INSERT INTO ring_manifest VALUES(?, ?, ?, ?)", ("/tmp/new.pcap", 456, "def", now - 5 * DAY))

        # Operator-managed tables: very old rows (90d old) must never be pruned
        old_ts = now - 90 * DAY
        self.db.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", old_ts))
        self.db.execute("INSERT INTO notes VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:ff", "keep me"))
        self.db.commit()

        ok = rf_collector.prune_db(self.db, now)
        self.assertTrue(ok)

        for table in ("rssi_hist", "cells", "phy", "sib1", "mib", "paging", "gnss"):
            rows = self.db.execute(f"SELECT ts FROM {table}").fetchall()
            self.assertEqual(len(rows), 1, f"expected 1 remaining row in {table}")
            self.assertAlmostEqual(rows[0][0], now - 6 * DAY)

        event_kinds = [
            row[0]
            for row in self.db.execute("SELECT kind FROM events ORDER BY ts").fetchall()
        ]
        self.assertEqual(event_kinds, ["mid", "new"])

        wifi_bssids = [r[0] for r in self.db.execute("SELECT bssid FROM wifi").fetchall()]
        self.assertEqual(wifi_bssids, ["aa:bb:cc:dd:ee:02"])

        manifest_paths = [r[0] for r in self.db.execute("SELECT path FROM ring_manifest").fetchall()]
        self.assertEqual(manifest_paths, ["/tmp/new.pcap"])

        # Operator-managed tables remain untouched
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM watch").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)

        # All lazy LTE and timestamp indexes exist
        indexes = self._index_names()
        for table in ("phy", "sib1", "mib", "paging", "ring_manifest", "gnss"):
            self.assertIn(f"idx_{table}_ts", indexes)
        self.assertIn("idx_wifi_last", indexes)

    def test_prune_db_skips_missing_lte_tables(self):
        now = 1_700_000_000.0
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:11", now - 9 * DAY, -70.0))
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:11", now - 1 * DAY, -65.0))
        self.db.commit()

        # None of phy, sib1, mib, paging, ring_manifest exist yet
        ok = rf_collector.prune_db(self.db, now)
        self.assertTrue(ok)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 1)

        indexes = self._index_names()
        for table in ("phy", "sib1", "mib", "paging", "ring_manifest"):
            self.assertNotIn(f"idx_{table}_ts", indexes)

    def test_prune_db_runs_truncate_wal_checkpoint(self):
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
        self.assertIn("PRAGMA wal_checkpoint(TRUNCATE)", executed_sql)

    def test_prune_db_skips_when_clock_unsynced_below_min_synced_epoch(self):
        self._create_lazy_lte_tables()
        self.db.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:aa", 100.0, -60.0))
        self.db.execute("INSERT INTO gnss VALUES(?, ?, ?, ?, ?, ?)", (100.0, 37.7, -122.4, 10.0, 6, 30.0))
        self.db.execute(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "EarlyAP", 6, 2437, -70, "WPA2", "V", 100.0, 100.0),
        )
        self.db.execute("INSERT INTO ring_manifest VALUES(?, ?, ?, ?)", ("/tmp/e.pcap", 10, "aaa", 100.0))
        self.db.commit()

        ok = rf_collector.prune_db(self.db, now=rf_collector.MIN_SYNCED_EPOCH_S - 10.0)
        self.assertTrue(ok)
        for tbl in ("rssi_hist", "gnss", "wifi", "ring_manifest"):
            self.assertEqual(self.db.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 1)

    def test_prune_db_enforces_max_db_bytes_ceiling(self):
        now = 1_750_000_000.0
        self.db.executemany(
            "INSERT INTO events VALUES(?, ?, ?, ?)",
            [(now - 60 + i, "rf", "bulk", "X" * 2048) for i in range(150)],
        )
        self.db.commit()

        from lab import runtime as lab_runtime

        ceiling = 131072
        before = lab_runtime.sqlite_db_bytes(self.db_path)
        self.assertGreater(before, ceiling)

        ok = rf_collector.prune_db(
            self.db,
            now=now + 10,
            batch_size=40,
            max_batches=20,
            max_db_bytes=ceiling,
            db_path=self.db_path,
        )
        self.assertTrue(ok)
        self.assertLessEqual(lab_runtime.sqlite_db_bytes(self.db_path), ceiling)

    def test_prune_db_size_cap_preserves_low_volume_tables_when_rssi_hist_dominates(self):
        self._create_lazy_lte_tables()
        now = 1_750_000_000.0

        self.db.executemany(
            "INSERT INTO rssi_hist VALUES(?, ?, ?)",
            [(f"w:{i % 200:02x}", now - 30000 + i, -65.0) for i in range(25000)],
        )
        self.db.executemany(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"aa:bb:cc:dd:ee:{i:02x}",
                    f"AP-{i}",
                    6,
                    2437,
                    -60,
                    "WPA2",
                    "Vendor",
                    now - 3600,
                    now - 60 + i,
                )
                for i in range(50)
            ],
        )
        self.db.executemany(
            "INSERT INTO events VALUES(?, ?, ?, ?)",
            [(now - 600 + i, "wifi", "audit", f"detail-{i}") for i in range(100)],
        )
        self.db.executemany(
            "INSERT INTO ring_manifest VALUES(?, ?, ?, ?)",
            [(f"/tmp/ring_{i}.pcap", 4096, f"sha{i:04x}", now - 600 + i) for i in range(50)],
        )
        self.db.executemany(
            "INSERT INTO gnss VALUES(?, ?, ?, ?, ?, ?)",
            [(now - 600 + i, 37.7, -122.4, 10.0, 8, 35.0) for i in range(20)],
        )
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        from lab import runtime as lab_runtime

        before = lab_runtime.sqlite_db_bytes(self.db_path)
        ceiling = before // 2
        self.assertGreater(before, ceiling)

        ok = rf_collector.prune_db(
            self.db,
            now=now + 10,
            max_db_bytes=ceiling,
            db_path=self.db_path,
        )
        self.assertTrue(ok)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 50)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 50)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM gnss").fetchone()[0], 20)
        self.assertLess(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 25000)
        self.assertLessEqual(lab_runtime.sqlite_db_bytes(self.db_path), ceiling)

    def test_prune_db_reclaims_preexisting_freelist_without_deleting_rows(self):
        self._create_lazy_lte_tables()
        now = 1_750_000_000.0

        self.db.executemany(
            "INSERT INTO rssi_hist VALUES(?, ?, ?)",
            [(f"w:{i % 100:02x}", now - 25000 + i, -62.0) for i in range(20000)],
        )
        self.db.executemany(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"aa:bb:cc:dd:ee:{i:02x}",
                    f"AP-{i}",
                    6,
                    2437,
                    -60,
                    "WPA2",
                    "Vendor",
                    now - 3600,
                    now - 60 + i,
                )
                for i in range(50)
            ],
        )
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # Leave pre-existing freelist pages without running VACUUM.
        self.db.execute("DELETE FROM rssi_hist WHERE rowid <= 16000")
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        from lab import runtime as lab_runtime

        before = lab_runtime.sqlite_db_bytes(self.db_path)
        live = lab_runtime._sqlite_live_bytes(self.db, self.db_path)
        ceiling = (before + live) // 2
        self.assertGreater(self.db.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertGreater(before, ceiling)
        self.assertLessEqual(live, ceiling)

        traced_sql = []
        self.db.set_trace_callback(traced_sql.append)
        try:
            ok = rf_collector.prune_db(
                self.db,
                now=now + 10,
                max_db_bytes=ceiling,
                db_path=self.db_path,
            )
        finally:
            self.db.set_trace_callback(None)

        vacuum_calls = [s for s in traced_sql if s.strip().upper().startswith("VACUUM")]
        self.assertTrue(ok)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 4000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 50)
        self.assertEqual(len(vacuum_calls), 1)
        self.assertLessEqual(lab_runtime.sqlite_db_bytes(self.db_path), ceiling)

    def test_explain_query_plan_uses_indexes_for_all_rf_db_tables(self):
        self._create_lazy_lte_tables()
        now = 1_750_000_000.0
        ok = rf_collector.prune_db(self.db, now=now)
        self.assertTrue(ok)

        self.assertEqual(len(rf_collector.TABLE_RETENTION_S), 10)
        for tbl in rf_collector.TABLE_RETENTION_S:
            col = rf_collector.TABLE_TS_COL.get(tbl, "ts")
            ret_plan = " ".join(
                str(r[-1])
                for r in self.db.execute(
                    f"EXPLAIN QUERY PLAN SELECT rowid FROM {tbl} WHERE {col} < ? LIMIT ?",
                    (now, 100),
                ).fetchall()
            )
            self.assertIn(
                f"idx_{tbl}_{col}",
                ret_plan,
                f"expected index idx_{tbl}_{col} in retention plan for {tbl}: {ret_plan}",
            )
            cap_plan = " ".join(
                str(r[-1])
                for r in self.db.execute(
                    f"EXPLAIN QUERY PLAN SELECT rowid FROM {tbl} ORDER BY {col} ASC, rowid ASC LIMIT ?",
                    (100,),
                ).fetchall()
            )
            self.assertIn(
                f"idx_{tbl}_{col}",
                cap_plan,
                f"expected index idx_{tbl}_{col} in size-cap plan for {tbl}: {cap_plan}",
            )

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


if __name__ == "__main__":
    unittest.main()
