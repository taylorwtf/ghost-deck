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
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:aa", now - 8 * DAY, -65.0))
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:aa", now - 6 * DAY, -60.0))

        self.db.execute("INSERT INTO cells(ts,sim,data) VALUES(?, ?, ?)", (now - 8 * DAY, "sim0", "[]"))
        self.db.execute("INSERT INTO cells(ts,sim,data) VALUES(?, ?, ?)", (now - 6 * DAY, "sim0", "[]"))

        self.db.execute("INSERT INTO phy VALUES(?, ?)", (now - 8 * DAY, -80))
        self.db.execute("INSERT INTO phy VALUES(?, ?)", (now - 6 * DAY, -75))

        self.db.execute("INSERT INTO sib1 VALUES(?, ?, ?, ?)", (now - 8 * DAY, 1, 100, "{}"))
        self.db.execute("INSERT INTO sib1 VALUES(?, ?, ?, ?)", (now - 6 * DAY, 2, 100, "{}"))

        self.db.execute("INSERT INTO mib VALUES(?, ?)", (now - 8 * DAY, "{}"))
        self.db.execute("INSERT INTO mib VALUES(?, ?)", (now - 6 * DAY, "{}"))

        self.db.execute("INSERT INTO paging VALUES(?, ?, ?)", (now - 8 * DAY, 1, 2))
        self.db.execute("INSERT INTO paging VALUES(?, ?, ?)", (now - 6 * DAY, 3, 4))

        self.db.execute("INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?, ?, ?, ?, ?, ?)", (now - 8 * DAY, 37.7, -122.4, 10.0, 8, 35.0))
        self.db.execute("INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?, ?, ?, ?, ?, ?)", (now - 6 * DAY, 37.8, -122.5, 12.0, 9, 36.0))

        # 30-day retention tables (events, wifi by last, ring_manifest by ts)
        self.db.execute("INSERT INTO events(ts,src,kind,data) VALUES(?, ?, ?, ?)", (now - 31 * DAY, "wifi", "old", "a"))
        self.db.execute("INSERT INTO events(ts,src,kind,data) VALUES(?, ?, ?, ?)", (now - 10 * DAY, "wifi", "mid", "b"))
        self.db.execute("INSERT INTO events(ts,src,kind,data) VALUES(?, ?, ?, ?)", (now - 1 * DAY, "wifi", "new", "c"))

        self.db.execute(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "OldAP", 6, 2437, -75, "WPA2", "Vendor", now - 90 * DAY, now - 31 * DAY),
        )
        self.db.execute(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:11", now - 9 * DAY, -70.0))
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:11", now - 1 * DAY, -65.0))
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
            "INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)",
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
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:aa", 100.0, -60.0))
        self.db.execute("INSERT INTO gnss(ts,lat,lon,alt,sats,cn0) VALUES(?, ?, ?, ?, ?, ?)", (100.0, 37.7, -122.4, 10.0, 6, 30.0))
        self.db.execute(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "EarlyAP", 6, 2437, -70, "WPA2", "V", 100.0, 100.0),
        )
        self.db.execute("INSERT INTO ring_manifest VALUES(?, ?, ?, ?)", ("/tmp/e.pcap", 10, "aaa", 100.0))
        self.db.commit()

        ok = rf_collector.prune_db(self.db, now=rf_collector.MIN_SYNCED_EPOCH_S - 10.0)
        self.assertFalse(ok)
        for tbl in ("rssi_hist", "gnss", "wifi", "ring_manifest"):
            self.assertEqual(self.db.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 1)

    def test_prune_db_enforces_max_db_bytes_ceiling(self):
        now = 1_750_000_000.0
        self.db.executemany(
            "INSERT INTO events(ts,src,kind,data) VALUES(?, ?, ?, ?)",
            [(now - 60 + i, "rf", "bulk", "X" * 2048) for i in range(150)],
        )
        self.db.commit()

        from lab import runtime as lab_runtime

        ceiling = 163840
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
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:old", now - 30 * DAY, -80.0))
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
            10_000.0, 10_000.0, 10_000.0, 10_001.0,
            10_015.0, 10_015.0, 10_016.0,
            13_599.0, 13_599.0, 13_600.0,
            13_600.0, 13_600.0, 13_600.0, 13_601.0,
        ])
        wall_values = iter([
            1_700_010_000.0,
            1_700_013_600.0,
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

    def test_main_loop_prunes_during_boot_hour_uptime(self):
        out_path = os.path.join(self.tmpdir, "deck_state.json")
        # Simulate boot-hour monotonic uptime (< 3600s):
        # iter 1: mono=10.0 -> prunes immediately (last_prune is None), sets last_prune=10.0
        # iter 2: mono=25.0 (diff 15 < 3600) -> skips
        # iter 3: mono=3599.0 (diff 3589 < 3600) -> skips
        # iter 4: mono=3610.0 (diff 3600 >= 3600) -> prunes, sets last_prune=3610.0
        mono_values = iter([
            10.0, 10.0, 10.0, 11.0,
            25.0, 25.0, 26.0,
            3599.0, 3599.0, 3600.0,
            3610.0, 3610.0, 3610.0, 3611.0,
        ])
        wall_values = iter([
            1_700_000_010.0,
            1_700_003_610.0,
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

        self.assertEqual(prune_calls, [1_700_000_010.0, 1_700_003_610.0])

    def test_main_loop_retries_immediately_after_clock_sync(self):
        out_path = os.path.join(self.tmpdir, "deck_state.json")
        unsynced = rf_collector.MIN_SYNCED_EPOCH_S - 100.0
        synced = 1_750_000_000.0
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:expired", synced - 10 * DAY, -80.0))
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:fresh", synced - 60.0, -55.0))
        self.db.commit()

        # iter 1: mono=15.0, unsynced clock -> prune_db skips (False), last_prune stays None
        # iter 2: mono=30.0 (15s later), synced clock -> prune_db runs (True), sets last_prune=30.0
        # iter 3: mono=45.0 (diff 15 < 3600), synced clock -> skips prune_db
        mono_values = iter([
            15.0, 15.0, 16.0,
            30.0, 30.0, 30.0, 31.0,
            45.0, 45.0, 46.0,
        ])
        wall_values = iter([
            unsynced,
            synced,
        ])
        sleep_calls = 0

        def _fake_sleep(_s):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 3:
                raise _StopLoop()

        real_prune_db = rf_collector.prune_db
        prune_results = []

        def _spy_prune(db, now):
            ok = real_prune_db(db, now)
            prune_results.append((now, ok))
            return ok

        with mock.patch.object(rf_collector, "OUT", out_path), \
             mock.patch.object(rf_collector, "db_init", return_value=self.db), \
             mock.patch.object(rf_collector, "load_oui", return_value={}), \
             mock.patch.object(rf_collector, "wpa", return_value="OK"), \
             mock.patch.object(rf_collector, "wifi_poll"), \
             mock.patch.object(rf_collector, "usb_poll"), \
             mock.patch.object(rf_collector, "lte_poll"), \
             mock.patch.object(rf_collector, "prune_db", side_effect=_spy_prune), \
             mock.patch.object(rf_collector.os.path, "exists", return_value=True), \
             mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: next(mono_values)), \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(wall_values)), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        self.assertEqual(prune_results, [(unsynced, False), (synced, True)])
        remaining = [r[0] for r in self.db.execute("SELECT key FROM rssi_hist ORDER BY ts")]
        self.assertEqual(remaining, ["w:fresh"])

    def test_main_loop_retries_immediately_after_prune_operational_error(self):
        out_path = os.path.join(self.tmpdir, "deck_state.json")
        now = 1_750_000_000.0
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:expired", now - 10 * DAY, -80.0))
        self.db.execute("INSERT INTO rssi_hist(key,ts,v) VALUES(?, ?, ?)", ("w:fresh", now - 60.0, -55.0))
        self.db.commit()

        class _FlakyLockDB:
            def __init__(self, inner):
                self._inner = inner
                self.should_fail = True
                self.rollbacks = 0

            def execute(self, sql, *args):
                if self.should_fail:
                    self.should_fail = False
                    raise sqlite3.OperationalError("database is locked")
                return self._inner.execute(sql, *args)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                self.rollbacks += 1
                return self._inner.rollback()

        flaky_db = _FlakyLockDB(self.db)

        # iter 1: mono=20.0 -> prune_db catches OperationalError (False), last_prune stays None
        # iter 2: mono=35.0 (15s later) -> retries prune_db immediately (True), sets last_prune=35.0
        # iter 3: mono=50.0 (diff 15 < 3600) -> skips prune_db
        mono_values = iter([
            20.0, 20.0, 21.0,
            35.0, 35.0, 35.0, 36.0,
            50.0, 50.0, 51.0,
        ])
        wall_values = iter([
            now,
            now + 15.0,
        ])
        sleep_calls = 0

        def _fake_sleep(_s):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 3:
                raise _StopLoop()

        real_prune_db = rf_collector.prune_db
        prune_results = []

        def _spy_prune(db, ts_now):
            ok = real_prune_db(db, ts_now)
            prune_results.append(ok)
            return ok

        with mock.patch.object(rf_collector, "OUT", out_path), \
             mock.patch.object(rf_collector, "db_init", return_value=flaky_db), \
             mock.patch.object(rf_collector, "load_oui", return_value={}), \
             mock.patch.object(rf_collector, "wpa", return_value="OK"), \
             mock.patch.object(rf_collector, "wifi_poll"), \
             mock.patch.object(rf_collector, "usb_poll"), \
             mock.patch.object(rf_collector, "lte_poll"), \
             mock.patch.object(rf_collector, "prune_db", side_effect=_spy_prune), \
             mock.patch.object(rf_collector, "log") as mock_log, \
             mock.patch.object(rf_collector.os.path, "exists", return_value=True), \
             mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: next(mono_values)), \
             mock.patch.object(rf_collector.time, "time", side_effect=lambda: next(wall_values)), \
             mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(_StopLoop):
                rf_collector.main()

        self.assertEqual(prune_results, [False, True])
        self.assertEqual(flaky_db.rollbacks, 1)
        mock_log.assert_called_once()
        self.assertIn("prune_db error:", mock_log.call_args[0][0])
        remaining = [r[0] for r in self.db.execute("SELECT key FROM rssi_hist ORDER BY ts")]
        self.assertEqual(remaining, ["w:fresh"])

    def test_db_init_enables_incremental_auto_vacuum(self):
        mode = self.db.execute("PRAGMA auto_vacuum").fetchone()[0]
        self.assertEqual(mode, 2)

    def test_size_cap_preserves_50_live_wifi_rows_and_emits_no_new_bss(self):
        from lab import runtime as lab_runtime

        now = 1_750_000_000.0
        # Seed 50 live Wi-Fi rows seen within the last 24 hours
        wifi_rows = [
            (
                f"aa:bb:cc:dd:00:{i:02x}",
                f"LiveAP-{i:02d}",
                6,
                2437,
                -55 - (i % 15),
                "[WPA2-PSK-CCMP]",
                "TestVendor",
                now - 5 * DAY,
                now - 60 - i,
            )
            for i in range(50)
        ]
        self.db.executemany(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            wifi_rows,
        )
        # Seed bulk telemetry rows (events + rssi_hist) pushing DB well above ceiling
        self.db.executemany(
            "INSERT INTO events(ts, src, kind, data) VALUES(?, ?, ?, ?)",
            [(now - 600 + i, "rf", "bulk", "X" * 2048) for i in range(180)],
        )
        self.db.executemany(
            "INSERT INTO rssi_hist(key, ts, v) VALUES(?, ?, ?)",
            [(f"w:aa:bb:cc:dd:00:{i % 50:02x}", now - 600 + i, -60.0) for i in range(400)],
        )
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 163840
        self.assertGreater(lab_runtime.sqlite_db_bytes(self.db_path), ceiling * 2)

        traced_sql = []
        self.db.set_trace_callback(traced_sql.append)
        try:
            ok = rf_collector.prune_db(
                self.db,
                now=now + 10,
                batch_size=40,
                max_batches=20,
                max_db_bytes=ceiling,
                db_path=self.db_path,
            )
        finally:
            self.db.set_trace_callback(None)

        self.assertTrue(ok)
        self.assertLessEqual(lab_runtime.sqlite_db_bytes(self.db_path), ceiling)

        # All 50 live Wi-Fi rows must be preserved with original first-seen timestamps
        remaining_wifi = self.db.execute(
            "SELECT bssid, first FROM wifi ORDER BY bssid"
        ).fetchall()
        self.assertEqual(len(remaining_wifi), 50)
        for _bssid, first_ts in remaining_wifi:
            self.assertAlmostEqual(first_ts, now - 5 * DAY)

        # Incremental reclamation should suffice without a full synchronous VACUUM
        inc_vac_calls = [
            s for s in traced_sql if "INCREMENTAL_VACUUM" in s.strip().upper()
        ]
        vacuum_calls = [s for s in traced_sql if s.strip().upper() == "VACUUM"]
        self.assertGreaterEqual(len(inc_vac_calls), 1)
        self.assertEqual(len(vacuum_calls), 0)

        # Subsequent wifi_poll() for the same 50 BSSIDs must emit zero new_bss events
        scan_lines = ["bssid / frequency / signal level / flags / ssid"]
        for i in range(50):
            scan_lines.append(
                f"aa:bb:cc:dd:00:{i:02x}\t2437\t{-55 - (i % 15)}\t[WPA2-PSK-CCMP]\tLiveAP-{i:02d}"
            )
        scan_output = "\n".join(scan_lines) + "\n"
        st = {}
        with mock.patch.object(rf_collector, "wpa", return_value=scan_output), \
             mock.patch.object(rf_collector.time, "time", return_value=now + 25):
            rf_collector.wifi_poll(self.db, {}, st)

        self.assertEqual(st.get("wifi"), "LIVE")
        self.assertEqual(st.get("wifi_networks"), 50)
        new_bss_count = self.db.execute(
            "SELECT COUNT(*) FROM events WHERE kind='new_bss'"
        ).fetchone()[0]
        self.assertEqual(new_bss_count, 0)
        # First-seen timestamps remain original (not reset to now + 25)
        for _bssid, first_ts in self.db.execute("SELECT bssid, first FROM wifi").fetchall():
            self.assertAlmostEqual(first_ts, now - 5 * DAY)

    def test_size_cap_excludes_wifi_and_ring_manifest_while_retaining_30d_expiry(self):
        from lab import runtime as lab_runtime

        self._create_lazy_lte_tables()
        now = 1_750_000_000.0
        recency_floor = rf_collector.WIFI_MIN_RECENCY_S
        # Seed Wi-Fi rows older than 24h but within 30d retention with large payloads
        within_30d_stale_rows = [
            (
                f"11:22:33:44:{i // 256:02x}:{i % 256:02x}",
                f"StaleAP-{i:04d}-" + ("S" * 1024),
                6,
                2437,
                -75,
                "[WPA2]",
                "V" * 1024,
                now - 10 * DAY,
                now - recency_floor - 3600 - i,
            )
            for i in range(160)
        ]
        # Seed 10 recent Wi-Fi rows (within 24h)
        recent_rows = [
            (
                f"aa:bb:cc:dd:ee:{i:02x}",
                f"RecentAP-{i:02d}",
                36,
                5180,
                -52,
                "[WPA2]",
                "Vendor",
                now - 10 * DAY,
                now - recency_floor if i == 0 else now - 60 * i,
            )
            for i in range(10)
        ]
        # Seed 1 expired Wi-Fi row (> 30d old) that must still age out via time-based retention
        expired_wifi = [
            (
                "ff:ee:dd:cc:bb:01",
                "ExpiredAP",
                6,
                2437,
                -85,
                "[WPA2]",
                "Vendor",
                now - 60 * DAY,
                now - 31 * DAY,
            )
        ]
        self.db.executemany(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            within_30d_stale_rows + recent_rows + expired_wifi,
        )
        # Seed ring_manifest rows: 5 within 30d (excluded from size-cap) + 1 expired (> 30d)
        self.db.executemany(
            "INSERT INTO ring_manifest VALUES(?, ?, ?, ?)",
            [
                (f"/tmp/ring_{i}.pcap", 4096, f"sha{i}", now - 5 * DAY - i)
                for i in range(5)
            ]
            + [("/tmp/ring_expired.pcap", 4096, "oldsha", now - 31 * DAY)],
        )
        # Operator-managed tables must stay untouched
        self.db.execute("INSERT INTO watch VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:00", now - 90 * DAY))
        self.db.execute("INSERT INTO notes VALUES(?, ?)", ("w:aa:bb:cc:dd:ee:00", "operator note"))
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 163840
        self.assertGreater(lab_runtime.sqlite_db_bytes(self.db_path), ceiling * 2)

        ok = rf_collector.prune_db(
            self.db,
            now=now,
            batch_size=40,
            max_batches=20,
            max_db_bytes=ceiling,
            db_path=self.db_path,
        )
        self.assertTrue(ok)

        remaining_bssids = {
            r[0] for r in self.db.execute("SELECT bssid FROM wifi").fetchall()
        }
        # Expired (>30d) Wi-Fi row is removed by time-based retention
        self.assertNotIn("ff:ee:dd:cc:bb:01", remaining_bssids)
        # All 170 Wi-Fi rows within 30 days are preserved (never evicted by size-cap)
        self.assertEqual(len(remaining_bssids), 160 + 10)
        # Ring manifest rows within 30d are preserved; expired row is removed
        remaining_manifests = {
            r[0] for r in self.db.execute("SELECT path FROM ring_manifest").fetchall()
        }
        self.assertEqual(
            remaining_manifests, {f"/tmp/ring_{i}.pcap" for i in range(5)}
        )
        # Operator tables remain intact
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM watch").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)

    def test_size_cap_preserves_wifi_and_ring_manifest_while_pruning_telemetry_proportionally(self):
        from lab import runtime as lab_runtime

        self._create_lazy_lte_tables()
        now = 1_750_000_000.0
        # Seed 50 live Wi-Fi rows and 10 ring_manifest rows
        self.db.executemany(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"aa:bb:cc:dd:33:{i:02x}",
                    f"LiveAP-{i:02d}",
                    6,
                    2437,
                    -55,
                    "[WPA2]",
                    "Vendor",
                    now - 5 * DAY,
                    now - 60 - i,
                )
                for i in range(50)
            ],
        )
        self.db.executemany(
            "INSERT INTO ring_manifest VALUES(?, ?, ?, ?)",
            [(f"/tmp/keep_{i}.pcap", 1024, f"sha{i}", now - 60 - i) for i in range(10)],
        )
        # Seed two telemetry tables in a 90% / 10% row ratio (450 events vs 50 cells)
        self.db.executemany(
            "INSERT INTO events(ts, src, kind, data) VALUES(?, ?, ?, ?)",
            [(now - 1000 + i, "rf", "bulk", "E" * 1024) for i in range(450)],
        )
        self.db.executemany(
            "INSERT INTO cells(ts, sim, data) VALUES(?, ?, ?)",
            [(now - 1000 + i, "sim0", "C" * 1024) for i in range(50)],
        )
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 262144
        self.assertGreater(lab_runtime.sqlite_db_bytes(self.db_path), ceiling * 2)

        # Single size-cap round of 100 rows should delete ~90 events and ~10 cells
        ok = rf_collector.prune_db(
            self.db,
            now=now + 10,
            batch_size=100,
            max_batches=1,
            max_db_bytes=ceiling,
            db_path=self.db_path,
        )
        self.assertTrue(ok)
        events_after_one = self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        cells_after_one = self.db.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
        self.assertEqual(events_after_one, 360)
        self.assertEqual(cells_after_one, 40)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 50)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 10)

        # Subsequent full prune brings DB below ceiling while preserving wifi and ring_manifest
        ok2 = rf_collector.prune_db(
            self.db,
            now=now + 20,
            batch_size=100,
            max_batches=20,
            max_db_bytes=ceiling,
            db_path=self.db_path,
        )
        self.assertTrue(ok2)
        self.assertLessEqual(lab_runtime.sqlite_db_bytes(self.db_path), ceiling)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 50)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 10)

    def test_explain_query_plan_uses_indexes_for_recency_floor_size_cap_queries(self):
        self._create_lazy_lte_tables()
        now = 1_750_000_000.0
        ok = rf_collector.prune_db(self.db, now=now)
        self.assertTrue(ok)

        for tbl in rf_collector.TABLE_RETENTION_S:
            col = rf_collector.TABLE_TS_COL.get(tbl, "ts")
            plan = " ".join(
                str(r[-1])
                for r in self.db.execute(
                    f"EXPLAIN QUERY PLAN SELECT rowid FROM {tbl} "
                    f"WHERE {col} < ? ORDER BY {col} ASC, rowid ASC LIMIT ?",
                    (now - 86400.0, 100),
                ).fetchall()
            )
            self.assertIn(
                f"idx_{tbl}_{col}",
                plan,
                f"expected index idx_{tbl}_{col} in recency-floor size-cap plan for {tbl}: {plan}",
            )
            self.assertNotIn("USE TEMP B-TREE", plan.upper())

    def test_prune_db_reclaims_legacy_freelist_bloat_with_zero_expired_rows(self):
        from lab import runtime as lab_runtime

        legacy_path = os.path.join(self.tmpdir, "legacy_rf.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
                  cipher TEXT,vendor TEXT,first REAL,last REAL,node_id TEXT NOT NULL DEFAULT 'n1',
                  PRIMARY KEY(node_id,bssid));
                CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT,
                  node_id TEXT NOT NULL DEFAULT 'n1');
                CREATE TABLE cells(ts REAL,sim TEXT,data TEXT,
                  node_id TEXT NOT NULL DEFAULT 'n1');
                CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL,
                  node_id TEXT NOT NULL DEFAULT 'n1');
                CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL,
                  node_id TEXT NOT NULL DEFAULT 'n1');
                """
            )
            now = 1_750_000_000.0
            conn.executemany(
                "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"aa:bb:cc:dd:11:{i:02x}",
                        f"LiveAP-{i:02d}",
                        6,
                        2437,
                        -58,
                        "[WPA2]",
                        "Vendor",
                        now - 2 * DAY,
                        now - 60 - i,
                    )
                    for i in range(10)
                ],
            )
            conn.executemany(
                "INSERT INTO events(ts, src, kind, data) VALUES(?, ?, ?, ?)",
                [(now - 600 + i, "rf", "bulk", "X" * 2048) for i in range(180)],
            )
            conn.commit()
            conn.execute("DELETE FROM events")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            ceiling = 100_000
            self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 0)
            self.assertGreater(conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
            self.assertGreater(lab_runtime.sqlite_db_bytes(legacy_path), ceiling)
            self.assertLessEqual(lab_runtime._sqlite_live_bytes(conn, legacy_path), ceiling)

            traced_sql = []
            conn.set_trace_callback(traced_sql.append)
            try:
                ok = rf_collector.prune_db(
                    conn,
                    now=now + 10,
                    batch_size=40,
                    max_batches=20,
                    max_db_bytes=ceiling,
                    db_path=legacy_path,
                )
            finally:
                conn.set_trace_callback(None)

            self.assertTrue(ok)
            self.assertEqual(
                len([s for s in traced_sql if s.strip().upper() == "VACUUM"]), 1
            )
            self.assertEqual(conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
            self.assertEqual(conn.execute("PRAGMA freelist_count").fetchone()[0], 0)
            self.assertLessEqual(lab_runtime.sqlite_db_bytes(legacy_path), ceiling)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 10
            )
        finally:
            conn.close()

    def test_prune_db_skips_vacuum_when_compacted_incremental_db_has_only_protected_wifi_rows(self):
        from lab import runtime as lab_runtime

        now = 1_750_000_000.0
        self.db.executemany(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"aa:bb:cc:dd:22:{i:02x}",
                    f"ProtectedAP-{i:02d}-" + ("S" * 1024),
                    36,
                    5180,
                    -54,
                    "[WPA2]",
                    "V" * 1024,
                    now - 2 * DAY,
                    now - 60 - i,
                )
                for i in range(60)
            ],
        )
        self.db.commit()
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ceiling = 65536
        self.assertEqual(self.db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        self.assertEqual(self.db.execute("PRAGMA freelist_count").fetchone()[0], 0)
        self.assertGreater(lab_runtime.sqlite_db_bytes(self.db_path), ceiling)

        traced_sql = []
        self.db.set_trace_callback(traced_sql.append)
        try:
            ok = rf_collector.prune_db(
                self.db,
                now=now + 10,
                batch_size=40,
                max_batches=20,
                max_db_bytes=ceiling,
                db_path=self.db_path,
            )
        finally:
            self.db.set_trace_callback(None)

        self.assertTrue(ok)
        self.assertEqual(
            len([s for s in traced_sql if s.strip().upper() == "VACUUM"]), 0
        )
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 60
        )


if __name__ == "__main__":
    unittest.main()
