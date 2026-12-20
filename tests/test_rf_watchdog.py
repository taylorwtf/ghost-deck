#!/usr/bin/env python3
"""Unit tests for deck/rf_watchdog.py deduplication, migration, watchlist fix, and dirty-gated writes."""

import json
import os
import shutil
import sqlite3
import subprocess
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

import rf_watchdog  # noqa: E402


def _init_watchdog_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        _init_watchdog_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._pending_alerts.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        rf_watchdog._pending_alerts.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_legacy_list_migration_on_load_and_compacts_disk(self):
        legacy = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "HomeNet", "first": 100.0}},
            "ssid_bss": {
                "HomeNet": [
                    ["aa:bb:cc:dd:ee:01", 2412],
                    ["aa:bb:cc:dd:ee:01", 2437],  # newer frequency should win
                    ["aa:bb:cc:dd:ee:02", 5180],
                    ["bad-only-one"],
                    None,
                    123,
                    ["", 2412],
                    ["aa:bb:cc:dd:ee:03", "not-a-number"],
                    ["aa:bb:cc:dd:ee:04", True],
                ],
                "EmptyNet": [],
                "CorruptNet": "unexpected-string",
                "AlreadyDict": {"11:22:33:44:55:66": 2462},
            },
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(legacy, f)

        base, dirty = rf_watchdog.load_base(self.base_path)
        self.assertTrue(dirty)
        self.assertEqual(
            base["ssid_bss"]["HomeNet"],
            {"aa:bb:cc:dd:ee:01": 2437, "aa:bb:cc:dd:ee:02": 5180},
        )
        self.assertEqual(base["ssid_bss"]["EmptyNet"], {})
        self.assertEqual(base["ssid_bss"]["CorruptNet"], {})
        self.assertEqual(base["ssid_bss"]["AlreadyDict"], {"11:22:33:44:55:66": 2462})

        # Running a cycle with initial dirty=True writes the compacted file even with empty wifi table.
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=dirty)
        self.assertTrue(wrote)
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(
            persisted["ssid_bss"]["HomeNet"],
            {"aa:bb:cc:dd:ee:01": 2437, "aa:bb:cc:dd:ee:02": 5180},
        )

        # Reloading the already-migrated file should report dirty=False.
        _, dirty_after = rf_watchdog.load_base(self.base_path)
        self.assertFalse(dirty_after)

    def test_repeated_bssid_deduplication_and_channel_change(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "CorpWiFi", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
            ("aa:bb:cc:dd:ee:02", "CorpWiFi", 11, 2462, -55, "WPA2", "Vendor", now_ts, now_ts),
        ])

        base, dirty = rf_watchdog.load_base(self.base_path)
        alerts = []

        # Cycle 1: new BSSIDs -> dirty and written.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=dirty)
        self.assertTrue(wrote)
        self.assertEqual(
            base["ssid_bss"]["CorpWiFi"],
            {"aa:bb:cc:dd:ee:01": 2412, "aa:bb:cc:dd:ee:02": 2462},
        )

        # Cycles 2..5: identical rows -> no duplicates, no watchdog.json rewrites.
        for _ in range(4):
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual(len(base["ssid_bss"]["CorpWiFi"]), 2)

        # Channel change on an existing BSSID -> updates mhz and writes watchdog.json.
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "CorpWiFi", 6, 2437, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertTrue(wrote)
        self.assertEqual(base["ssid_bss"]["CorpWiFi"]["aa:bb:cc:dd:ee:01"], 2437)
        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["ssid_bss"]["CorpWiFi"]["aa:bb:cc:dd:ee:01"], 2437)

    def _fetch_events(self, kind=None):
        conn = sqlite3.connect(self.db_path)
        try:
            if kind is None:
                return conn.execute("SELECT ts, src, kind, data FROM events").fetchall()
            return conn.execute(
                "SELECT ts, src, kind, data FROM events WHERE kind = ?", (kind,)
            ).fetchall()
        finally:
            conn.close()

    def test_evil_twin_detection(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:00:00:00:00:01", "CafeWiFi", 1, 2412, -45, "WPA2", "V", now_ts, now_ts),
            ("aa:00:00:00:00:02", "CafeWiFi", 6, 2437, -48, "WPA2", "V", now_ts, now_ts),  # |2437-2412| == 25 -> EVIL_TWIN
            ("bb:00:00:00:00:01", "FarWiFi", 1, 2412, -45, "WPA2", "V", now_ts, now_ts),
            ("bb:00:00:00:00:02", "FarWiFi", 11, 2462, -48, "WPA2", "V", now_ts, now_ts),  # |2462-2412| == 50 -> no alert
            ("cc:00:00:00:00:01", "<hidden>", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
            ("cc:00:00:00:00:02", "<hidden>", 1, 2412, -50, "WPA2", "V", now_ts, now_ts),
        ])

        expected_key = "EVIL_TWIN:CafeWiFi:aa:00:00:00:00:01:aa:00:00:00:00:02"
        base = {"bssids": {}, "ssid_bss": {}}
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)

        evil_alerts = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts), 1)
        self.assertEqual(evil_alerts[0]["sev"], "HIGH")
        self.assertEqual(evil_alerts[0]["key"], expected_key)
        self.assertIn("aa:00:00:00:00:02@2437 vs aa:00:00:00:00:01@2412", evil_alerts[0]["data"])
        self.assertNotIn("<hidden>", base["ssid_bss"])

        # Emitted EVIL_TWIN alert must be persisted to SQLite events.
        evil_events = self._fetch_events("EVIL_TWIN")
        self.assertEqual(len(evil_events), 1)
        self.assertEqual(evil_events[0][1], "watchdog")
        self.assertEqual(evil_events[0][2], "EVIL_TWIN")
        self.assertEqual(evil_events[0][3], evil_alerts[0]["data"])

        # Cycle 2 evaluates the reversed BSSID pair (01 vs 02) and must not emit a duplicate.
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)
        evil_alerts_c2 = [a for a in alerts if a.get("rule") == "EVIL_TWIN"]
        self.assertEqual(len(evil_alerts_c2), 1)
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)

        # Even if alerts list is cleared within the cooldown window, fresh() must suppress the reversed pair.
        base, alerts_after_clear, _ = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertEqual([a for a in alerts_after_clear if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(len(self._fetch_events("EVIL_TWIN")), 1)

    def test_evil_twin_suppresses_stale_and_missing_wifi_rows(self):
        now_ts = time.time()
        stale_ts = now_ts - (7 * 86400)
        self._insert_wifi([
            # Both APs stale (7 days old)
            ("aa:11:00:00:00:01", "StaleBoth", 1, 2412, -50, "WPA2", "V", stale_ts, stale_ts),
            ("aa:11:00:00:00:02", "StaleBoth", 6, 2437, -50, "WPA2", "V", stale_ts, stale_ts),
            # One AP stale, one AP fresh
            ("aa:22:00:00:00:01", "StaleOne", 1, 2412, -50, "WPA2", "V", stale_ts, stale_ts),
            ("aa:22:00:00:00:02", "StaleOne", 6, 2437, -50, "WPA2", "V", now_ts, now_ts),
            # Fresh AP with null-last peer in wifi table
            ("aa:33:00:00:00:01", "NullLast", 1, 2412, -50, "WPA2", "V", now_ts, None),
            ("aa:33:00:00:00:02", "NullLast", 6, 2437, -50, "WPA2", "V", now_ts, now_ts),
            # Fresh AP whose peer exists only in baseline ssid_bss (not in wifi table)
            ("aa:44:00:00:00:02", "BaselineOnlyPeer", 6, 2437, -50, "WPA2", "V", now_ts, now_ts),
        ])

        base = {
            "bssids": {},
            "ssid_bss": {
                "BaselineOnlyPeer": {"aa:44:00:00:00:01": 2412},
            },
        }
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=False)
        base, alerts, _ = rf_watchdog.run_cycle(base, alerts, dirty=False)

        self.assertEqual([a for a in alerts if a.get("rule") == "EVIL_TWIN"], [])
        self.assertEqual(self._fetch_events("EVIL_TWIN"), [])
        # Baseline ssid_bss tracking must still record seen BSSIDs regardless of recency.
        self.assertEqual(
            base["ssid_bss"]["StaleBoth"],
            {"aa:11:00:00:00:01": 2412, "aa:11:00:00:00:02": 2437},
        )
        self.assertEqual(
            base["ssid_bss"]["BaselineOnlyPeer"],
            {"aa:44:00:00:00:01": 2412, "aa:44:00:00:00:02": 2437},
        )

    def test_watchlist_cycle1_ts_and_no_per_key_sqlite_queries(self):
        now_ts = time.time()
        self._insert_wifi([
            ("de:ad:be:ef:00:01", "WatchedNet", 1, 2412, -60, "WPA2", "V", now_ts - 3600, now_ts - 10),
            ("de:ad:be:ef:00:02", "WatchedNet", 11, 2462, -60, "WPA2", "V", now_ts - 3600, now_ts - 20),
        ])
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:01", now_ts - 4000))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:de:ad:be:ef:00:02", now_ts - 4000))
        conn.commit()
        conn.close()

        # Pre-seed watch_state with a gap > 1800s so cycle 1 evaluates ts - last_seen immediately.
        base = {
            "bssids": {
                "de:ad:be:ef:00:01": {"ssid": "WatchedNet", "first": now_ts - 3600},
                "de:ad:be:ef:00:02": {"ssid": "WatchedNet", "first": now_ts - 3600},
            },
            "ssid_bss": {
                "WatchedNet": {
                    "de:ad:be:ef:00:01": 2412,
                    "de:ad:be:ef:00:02": 2462,
                }
            },
            "watch_state": {
                "w:de:ad:be:ef:00:01": {"last": now_ts - 2500},
                "w:de:ad:be:ef:00:02": {"last": now_ts - 20},
                "w:stale:key": {"last": now_ts - 5000},
            },
        }

        executed_sql = []
        orig_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = orig_connect(*args, **kwargs)
            c.set_trace_callback(executed_sql.append)
            return c

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracing_connect):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        # Cycle 1 must fire WATCHLIST_SEEN without UnboundLocalError on ts.
        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertIn("w:de:ad:be:ef:00:01", wl_alerts[0]["msg"])
        self.assertTrue(wrote)
        self.assertNotIn("w:stale:key", base["watch_state"])
        self.assertAlmostEqual(base["watch_state"]["w:de:ad:be:ef:00:01"]["last"], now_ts - 10, places=3)

        # Verify no per-key SELECT last FROM wifi WHERE bssid=? queries were executed.
        per_key_queries = [q for q in executed_sql if "WHERE bssid" in q or "where bssid" in q]
        self.assertEqual(per_key_queries, [])

        # Next cycle with identical wifi timestamps and watch table should not mark dirty.
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)

    def test_skips_watchdog_json_writes_on_unchanged_cycles_while_updating_state(self):
        now_ts = time.time()
        self._insert_wifi([
            ("11:22:33:44:55:01", "OpenCafe", 1, 2412, -52, "OPEN", "V", now_ts, now_ts),
        ])
        with open(self.lte_state_path, "w", encoding="utf-8") as f:
            json.dump({"cells": [{"pci": 101, "tac": 202, "earfcn": 1950, "t": now_ts}]}, f)
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}}, f)
        with open(self.paging_obs_path, "w", encoding="utf-8") as f:
            json.dump({"recs": 10}, f)

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        replaces = []
        orig_replace = os.replace

        def tracked_replace(src, dst):
            replaces.append(dst)
            return orig_replace(src, dst)

        with mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace):
            # Cycle 1: populates bssids, ssid_bss, cipher_evt, cells, mib, paging_recs -> writes both OUT and BASE.
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.out_path, replaces)
            self.assertIn(self.base_path, replaces)

            # Cycle 2: completely unchanged -> writes OUT only, skips BASE.
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual(replaces, [self.out_path])

            # Cycle 3: paging_recs changes -> triggers BASE write and PAGING_SPIKE alert.
            with open(self.paging_obs_path, "w", encoding="utf-8") as f:
                json.dump({"recs": 100}, f)
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.base_path, replaces)
            self.assertTrue(any(a.get("rule") == "PAGING_SPIKE" for a in alerts))

            # Cycle 4: MIB changes -> triggers CELL_RECONFIG and BASE write.
            with open(self.mib_obs_path, "w", encoding="utf-8") as f:
                json.dump({"last": {"dl_bw": 100, "phich": 1, "part_earfcn": 1950}}, f)
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.base_path, replaces)
            self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))

            # Cycle 5: wd_reset -> clears baseline and writes BASE.
            with open(self.wd_reset_path, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            replaces.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertTrue(wrote)
            self.assertIn(self.base_path, replaces)
            self.assertTrue(any(a.get("rule") == "BASELINE" for a in alerts))

    def test_combined_new_bssid_and_mib_change_in_wal_uses_single_timeout15_connection(self):
        # Put database into WAL mode (matching rf_collector.py) to reproduce the former self-deadlock.
        conn = sqlite3.connect(self.db_path)
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        conn.close()
        self.assertEqual(mode.lower(), "wal")

        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:99", "DeadlockNet", 1, 2412, -48, "WPA2", "Vendor", now_ts, now_ts),
        ])
        old_fp = {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}
        new_fp = {"dl_bw": 100, "phich": 2, "part_earfcn": 1950}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        base = {"bssids": {}, "ssid_bss": {}, "mib": dict(old_fp)}
        connect_calls = []
        orig_connect = sqlite3.connect

        def tracked_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return orig_connect(*args, **kwargs)

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=tracked_connect):
            t0 = time.monotonic()
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 2.0, f"run_cycle took {elapsed:.3f}s (possible SQLite lock contention)")
        self.assertEqual(len(connect_calls), 1, f"expected 1 sqlite3.connect call, got {connect_calls}")
        self.assertEqual(connect_calls[0][0], (self.db_path,))
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)

        self.assertTrue(wrote)
        self.assertEqual(base["mib"], new_fp)
        self.assertTrue(any(a.get("rule") == "NEW_BSSID" for a in alerts))
        self.assertTrue(any(a.get("rule") == "CELL_RECONFIG" for a in alerts))

        new_bssid_events = self._fetch_events("NEW_BSSID")
        reconfig_events = self._fetch_events("CELL_RECONFIG")
        self.assertEqual(len(new_bssid_events), 1)
        self.assertEqual(len(reconfig_events), 1)
        self.assertEqual(reconfig_events[0][1], "watchdog")
        self.assertEqual(json.loads(reconfig_events[0][3]), new_fp)

        with open(self.base_path, "r", encoding="utf-8") as f:
            persisted = json.load(f)
        self.assertEqual(persisted["mib"], new_fp)

    def test_mib_obs_missing_or_invalid_json_ignored_but_db_errors_propagate(self):
        # Missing MIB_OBS file should be ignored cleanly.
        base = {"bssids": {}, "ssid_bss": {}, "mib": {"dl_bw": 50, "phich": 1, "part_earfcn": 1950}}
        base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)
        self.assertFalse(wrote)
        self.assertEqual([a for a in alerts if a.get("rule") == "CELL_RECONFIG"], [])

        # Invalid JSON in MIB_OBS should be ignored cleanly.
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            f.write("{not valid json")
        base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertFalse(wrote)
        self.assertEqual([a for a in alerts if a.get("rule") == "CELL_RECONFIG"], [])

        # Database OperationalError during CELL_RECONFIG insert must not be swallowed, and db must close.
        new_fp = {"dl_bw": 100, "phich": 1, "part_earfcn": 1950}
        with open(self.mib_obs_path, "w", encoding="utf-8") as f:
            json.dump({"last": new_fp}, f)

        closed = {"count": 0}
        orig_connect = sqlite3.connect

        class FailingReconfigConn:
            def __init__(self, real_conn):
                self._conn = real_conn

            def execute(self, sql, params=()):
                if "CELL_RECONFIG" in params:
                    raise sqlite3.OperationalError("database is locked")
                return self._conn.execute(sql, params)

            def commit(self):
                return self._conn.commit()

            def close(self):
                closed["count"] += 1
                return self._conn.close()

        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=lambda *a, **kw: FailingReconfigConn(orig_connect(*a, **kw))):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(base, alerts, dirty=False)
        self.assertEqual(closed["count"], 1)

    def test_main_recovers_from_sqlite_operational_error_preserving_state(self):
        import io

        class StopLoop(Exception):
            pass

        initial_base = {"bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "Home", "first": 1.0}}, "ssid_bss": {}}
        seen_calls = []
        sleep_calls = []

        def fake_run_cycle(base, alerts, dirty=False):
            seen_calls.append((dict(base), list(alerts), dirty, dict(rf_watchdog.ALERT_T)))
            if len(seen_calls) == 1:
                # Populate alerts and ALERT_T on cycle 1; dirty starts True and succeeds.
                rf_watchdog.fresh("TEST_RULE", "k1")
                alerts.append({"ts": "t1", "sev": "INFO", "rule": "TEST_RULE", "data": "d1"})
                return base, alerts, True
            if len(seen_calls) == 2:
                # Cycle 2 hits transient SQLite lock contention.
                raise sqlite3.OperationalError("database is locked")
            # Cycle 3 succeeds after recovery.
            return base, alerts, False

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 3:
                raise StopLoop()

        stderr_buf = io.StringIO()
        with mock.patch("rf_watchdog.load_base", return_value=(initial_base, True)), \
             mock.patch("rf_watchdog.run_cycle", side_effect=fake_run_cycle), \
             mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep), \
             mock.patch("sys.stderr", stderr_buf):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(sleep_calls, [rf_watchdog.CYCLE, rf_watchdog.CYCLE, rf_watchdog.CYCLE])
        self.assertIn("database is locked", stderr_buf.getvalue())
        # Cycle 3 must still have the alerts and ALERT_T cooldown from cycle 1.
        self.assertEqual(len(seen_calls[2][1]), 1)
        self.assertEqual(seen_calls[2][1][0]["rule"], "TEST_RULE")
        self.assertTrue(len(seen_calls[2][3]) >= 1)

        # Also verify pending dirty=True is preserved when cycle 1 itself fails with OperationalError.
        dirty_calls = []
        sleep_calls.clear()

        def failing_first_cycle(base, alerts, dirty=False):
            dirty_calls.append(dirty)
            if len(dirty_calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return base, alerts, True

        def fake_sleep_two(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 2:
                raise StopLoop()

        stderr_buf2 = io.StringIO()
        with mock.patch("rf_watchdog.load_base", return_value=(dict(initial_base), True)), \
             mock.patch("rf_watchdog.run_cycle", side_effect=failing_first_cycle), \
             mock.patch("rf_watchdog.time.sleep", side_effect=fake_sleep_two), \
             mock.patch("sys.stderr", stderr_buf2):
            with self.assertRaises(StopLoop):
                rf_watchdog.main()

        self.assertEqual(dirty_calls, [True, True])
        self.assertEqual(sleep_calls, [rf_watchdog.CYCLE, rf_watchdog.CYCLE])
        self.assertIn("database is locked", stderr_buf2.getvalue())


class TestRfWatchdogHaPush(unittest.TestCase):
    def setUp(self):
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_ha_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")
        self.token_path = os.path.join(self.tmpdir, "ha_token")

        _init_watchdog_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)
        with open(self.token_path, "w", encoding="utf-8") as f:
            f.write("test-secret-token\n")

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "HA_URL": rf_watchdog.HA_URL,
            "HA_TOKEN_FILE": rf_watchdog.HA_TOKEN_FILE,
            "HA_TIMEOUT": rf_watchdog.HA_TIMEOUT,
            "HA_QUEUE_MAX": rf_watchdog.HA_QUEUE_MAX,
            "HA_BACKOFF_BASE": rf_watchdog.HA_BACKOFF_BASE,
            "HA_BACKOFF_MAX": rf_watchdog.HA_BACKOFF_MAX,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.HA_TOKEN_FILE = self.token_path
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()

    def tearDown(self):
        rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_default_ha_url_env_override_and_trailing_slash_stripping(self):
        self.assertEqual(self._orig_attrs["HA_URL"], "http://192.168.137.1:8123")
        self.assertNotIn("172.20.10.8", self._orig_attrs["HA_URL"])
        self.assertEqual(self._orig_attrs["HA_TOKEN_FILE"], "/root/deck/ha_token")

        env = dict(os.environ)
        env["HA_URL"] = "http://10.0.0.55:8123/"
        proc = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import rf_watchdog; print(rf_watchdog.HA_URL)", DECK_DIR],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "http://10.0.0.55:8123/")

        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append((req.full_url, req.get_method(), req.get_header("Authorization"), json.loads(req.data.decode()), timeout))
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        rf_watchdog.HA_URL = "http://192.168.137.1:8123///"
        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v"}))
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertEqual(len(captured), 1)
        url, method, auth, payload, timeout = captured[0]
        self.assertEqual(url, "http://192.168.137.1:8123/api/states/sensor.rfdeck_link")
        self.assertEqual(method, "POST")
        self.assertEqual(auth, "Bearer test-secret-token")
        self.assertEqual(payload, {"state": "LIVE", "attributes": {"deck": "tb-x704v"}})
        self.assertEqual(timeout, rf_watchdog.HA_TIMEOUT)
        self.assertLessEqual(timeout, 3)

    def test_skips_cleanly_when_token_missing_or_ha_url_empty(self):
        with mock.patch("rf_watchdog.urllib.request.urlopen") as mock_urlopen:
            # Missing token file
            rf_watchdog.HA_TOKEN_FILE = os.path.join(self.tmpdir, "does_not_exist")
            rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {})
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)
            mock_urlopen.assert_not_called()

            # Empty/whitespace token file
            with open(self.token_path, "w", encoding="utf-8") as f:
                f.write("   \n")
            rf_watchdog.HA_TOKEN_FILE = self.token_path
            rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {})
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)
            mock_urlopen.assert_not_called()

            # Empty or slash-only HA_URL
            with open(self.token_path, "w", encoding="utf-8") as f:
                f.write("valid-token\n")
            for empty_url in ("", "   ", "///"):
                rf_watchdog.HA_URL = empty_url
                self.assertFalse(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {}))
            self.assertIsNone(rf_watchdog._ha_worker)
            mock_urlopen.assert_not_called()

    def test_persists_out_and_base_before_ha_push_and_delivery(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:01", "OrderNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])

        events = []
        orig_replace = os.replace
        orig_ha_push = rf_watchdog.ha_push

        def tracked_replace(src, dst):
            res = orig_replace(src, dst)
            if dst == self.out_path:
                events.append("replace:OUT")
            elif dst == self.base_path:
                events.append("replace:BASE")
            return res

        def tracked_ha_push(entity, state, attrs):
            self.assertTrue(os.path.exists(self.out_path), "OUT must exist before ha_push")
            self.assertTrue(os.path.exists(self.base_path), "BASE must exist before ha_push")
            events.append(f"push:{entity}")
            return orig_ha_push(entity, state, attrs)

        def fake_urlopen(req, timeout=None):
            self.assertTrue(os.path.exists(self.out_path), "OUT must exist before HTTP delivery")
            self.assertTrue(os.path.exists(self.base_path), "BASE must exist before HTTP delivery")
            events.append(f"http:{req.full_url.rsplit('/', 1)[-1]}")
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        with mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace), \
             mock.patch("rf_watchdog.ha_push", side_effect=tracked_ha_push), \
             mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=fake_urlopen):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)

        self.assertTrue(wrote)
        self.assertGreaterEqual(len(events), 4)
        out_idx = events.index("replace:OUT")
        base_idx = events.index("replace:BASE")
        first_push_idx = min(i for i, e in enumerate(events) if e.startswith("push:"))
        self.assertLess(out_idx, first_push_idx)
        self.assertLess(base_idx, first_push_idx)
        self.assertIn("http:sensor.rfdeck_alert", events)
        self.assertIn("http:sensor.rfdeck_link", events)

    def test_run_cycle_non_blocking_when_ha_stalls(self):
        now_ts = time.time()
        self._insert_wifi([
            (f"aa:bb:cc:dd:ee:{i:02x}", f"BurstNet{i}", 1, 2412, -55, "WPA2", "Vendor", now_ts, now_ts)
            for i in range(10)
        ])

        started = threading.Event()
        release = threading.Event()

        def stalling_urlopen(req, timeout=None):
            started.set()
            release.wait(timeout=5.0)
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        try:
            with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=stalling_urlopen):
                t0 = time.monotonic()
                base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
                elapsed = time.monotonic() - t0

                self.assertTrue(wrote)
                self.assertEqual(len(alerts), 10)
                self.assertLess(elapsed, 0.5, f"run_cycle blocked for {elapsed:.3f}s during HA stall")
                self.assertTrue(os.path.exists(self.out_path))
                self.assertTrue(os.path.exists(self.base_path))
                self.assertTrue(started.wait(timeout=2.0), "background HA worker did not start delivery")
        finally:
            release.set()
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)

    def test_bounded_queue_drops_overflow_without_blocking(self):
        rf_watchdog.HA_QUEUE_MAX = 3
        entered = threading.Event()
        release = threading.Event()

        def blocking_urlopen(req, timeout=None):
            entered.set()
            release.wait(timeout=5.0)
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        try:
            with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=blocking_urlopen):
                self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_alert", "NEW_BSSID", {"i": 0}))
                self.assertTrue(entered.wait(timeout=2.0))
                results = [
                    rf_watchdog.ha_push("sensor.rfdeck_alert", "NEW_BSSID", {"i": i})
                    for i in range(1, 10)
                ]
                self.assertEqual(results[:3], [True, True, True])
                self.assertTrue(all(r is False for r in results[3:]))
        finally:
            release.set()
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=False)

    def test_consecutive_failure_cooldown_backoff_drops_and_recovers(self):
        rf_watchdog.HA_BACKOFF_BASE = 0.15
        rf_watchdog.HA_BACKOFF_MAX = 1.0
        calls = []

        def flaky_urlopen(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise OSError("network unreachable")
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = b"{}"
            return resp

        with mock.patch("rf_watchdog.urllib.request.urlopen", side_effect=flaky_urlopen):
            for i in range(5):
                self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_alert", "NEW_BSSID", {"i": i}))
            rf_watchdog._ha_queue.join()
            # First call fails and engages cooldown; remaining 4 in burst are dropped.
            self.assertEqual(len(calls), 1)
            self.assertEqual(rf_watchdog._ha_consec_fails, 1)

            # After cooldown expires, subsequent push attempts delivery and resets failure count.
            time.sleep(0.2)
            self.assertTrue(rf_watchdog.ha_push("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v"}))
            rf_watchdog._ha_queue.join()
            self.assertEqual(len(calls), 2)
            self.assertEqual(rf_watchdog._ha_consec_fails, 0)
            rf_watchdog.stop_ha_worker(timeout=2.0, drain=True)


class TestRfWatchdogDurability(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_durability_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        _init_watchdog_db(self.db_path)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        self._orig_attrs = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.WD_RESET = self.wd_reset_path
        rf_watchdog.LTE_STATE = self.lte_state_path
        rf_watchdog.MIB_OBS = self.mib_obs_path
        rf_watchdog.PAGING_OBS = self.paging_obs_path
        rf_watchdog.ha_push = lambda *args, **kwargs: None
        rf_watchdog._hb = 0
        rf_watchdog.ALERT_T.clear()
        rf_watchdog._pending_alerts.clear()

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        rf_watchdog._pending_alerts.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_wifi(self, rows):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT OR REPLACE INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
        conn.close()

    def test_atomic_write_json_fsyncs_before_replace_and_leaves_no_tmp(self):
        target = os.path.join(self.tmpdir, "state.json")
        events = []
        orig_fsync = os.fsync
        orig_replace = os.replace

        def tracked_fsync(fd):
            events.append("fsync")
            return orig_fsync(fd)

        def tracked_replace(src, dst):
            self.assertEqual(os.path.dirname(src), os.path.dirname(os.path.abspath(dst)))
            events.append(("replace", dst))
            return orig_replace(src, dst)

        with mock.patch("rf_watchdog.os.fsync", side_effect=tracked_fsync), \
             mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace):
            rf_watchdog._atomic_write_json(target, {"ok": True, "n": 7})

        self.assertEqual(events, ["fsync", ("replace", target)])
        with open(target, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"ok": True, "n": 7})
        leftovers = [name for name in os.listdir(self.tmpdir) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_atomic_write_json_cleans_up_tmp_on_fsync_or_dump_error(self):
        target = os.path.join(self.tmpdir, "state.json")
        with open(target, "w", encoding="utf-8") as f:
            json.dump({"original": True}, f)

        # Error during os.fsync must clean up temp file and preserve existing target.
        with mock.patch("rf_watchdog.os.fsync", side_effect=OSError("disk I/O error")):
            with self.assertRaises(OSError):
                rf_watchdog._atomic_write_json(target, {"updated": True})

        with open(target, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"original": True})
        self.assertEqual([n for n in os.listdir(self.tmpdir) if n.endswith(".tmp")], [])

        # Error during json.dump (unserializable object) must clean up temp file.
        with self.assertRaises(TypeError):
            rf_watchdog._atomic_write_json(target, {"bad": object()})

        with open(target, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"original": True})
        self.assertEqual([n for n in os.listdir(self.tmpdir) if n.endswith(".tmp")], [])

    def test_run_cycle_fsyncs_out_and_base_before_replace(self):
        now_ts = time.time()
        self._insert_wifi([
            ("aa:bb:cc:dd:ee:10", "SyncNet", 1, 2412, -50, "WPA2", "Vendor", now_ts, now_ts),
        ])
        events = []
        orig_fsync = os.fsync
        orig_replace = os.replace

        def tracked_fsync(fd):
            events.append("fsync")
            return orig_fsync(fd)

        def tracked_replace(src, dst):
            events.append(("replace", dst))
            return orig_replace(src, dst)

        with mock.patch("rf_watchdog.os.fsync", side_effect=tracked_fsync), \
             mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)
            self.assertTrue(wrote)
            self.assertEqual(
                events,
                ["fsync", ("replace", self.out_path), "fsync", ("replace", self.base_path)],
            )

            # Unchanged cycle writes OUT only with fsync before replace.
            events.clear()
            base, alerts, wrote = rf_watchdog.run_cycle(base, alerts, dirty=False)
            self.assertFalse(wrote)
            self.assertEqual(events, ["fsync", ("replace", self.out_path)])

    def test_wd_reset_preserved_on_mid_cycle_sqlite_error_and_applied_next_cycle(self):
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(time.time()))

        old_base = {
            "bssids": {"aa:bb:cc:dd:ee:01": {"ssid": "OldNet", "first": 100.0}},
            "ssid_bss": {"OldNet": {"aa:bb:cc:dd:ee:01": 2412}},
        }
        with open(self.base_path, "w", encoding="utf-8") as f:
            json.dump(old_base, f)

        # Simulate mid-cycle SQLite OperationalError.
        with mock.patch("rf_watchdog.sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                rf_watchdog.run_cycle(dict(old_base), [], dirty=False)

        # WD_RESET must still exist because BASE was not persisted.
        self.assertTrue(os.path.exists(self.wd_reset_path))

        # Next successful cycle applies reset, persists cleared BASE, then unlinks WD_RESET.
        events = []
        orig_replace = os.replace
        orig_unlink = os.unlink

        def tracked_replace(src, dst):
            events.append(("replace", dst))
            return orig_replace(src, dst)

        def tracked_unlink(p):
            events.append(("unlink", p))
            return orig_unlink(p)

        with mock.patch("rf_watchdog.os.replace", side_effect=tracked_replace), \
             mock.patch("rf_watchdog.os.unlink", side_effect=tracked_unlink):
            base, alerts, wrote = rf_watchdog.run_cycle(dict(old_base), [], dirty=False)

        self.assertTrue(wrote)
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(os.path.exists(self.wd_reset_path))
        self.assertTrue(any(a.get("rule") == "BASELINE" for a in alerts))
        base_idx = events.index(("replace", self.base_path))
        unlink_idx = events.index(("unlink", self.wd_reset_path))
        self.assertLess(base_idx, unlink_idx)

    def test_wd_reset_preserved_when_base_write_fails(self):
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(time.time()))

        orig_atomic = rf_watchdog._atomic_write_json

        def fail_on_base(path, obj):
            if path == self.base_path:
                raise OSError("ENOSPC")
            return orig_atomic(path, obj)

        with mock.patch("rf_watchdog._atomic_write_json", side_effect=fail_on_base):
            with self.assertRaises(OSError):
                rf_watchdog.run_cycle({"bssids": {"a": {}}, "ssid_bss": {}}, [], dirty=False)

        self.assertTrue(os.path.exists(self.wd_reset_path))

    def test_wd_reset_external_removal_before_unlink_is_tolerated(self):
        with open(self.wd_reset_path, "w", encoding="utf-8") as f:
            f.write(str(time.time()))

        orig_atomic = rf_watchdog._atomic_write_json

        def write_and_remove_reset(path, obj):
            orig_atomic(path, obj)
            if path == self.base_path and os.path.exists(self.wd_reset_path):
                os.unlink(self.wd_reset_path)

        with mock.patch("rf_watchdog._atomic_write_json", side_effect=write_and_remove_reset):
            base, alerts, wrote = rf_watchdog.run_cycle({"bssids": {"a": {}}, "ssid_bss": {}}, [], dirty=False)

        self.assertTrue(wrote)
        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(os.path.exists(self.wd_reset_path))

    def test_load_base_missing_file_is_silent(self):
        import io

        pushed = []
        rf_watchdog.ha_push = lambda *args: pushed.append(args)
        stderr_buf = io.StringIO()

        with mock.patch("sys.stderr", stderr_buf):
            base, dirty = rf_watchdog.load_base(self.base_path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        self.assertEqual(stderr_buf.getvalue(), "")
        self.assertEqual(pushed, [])
        self.assertEqual(rf_watchdog._pending_alerts, [])
        corrupt_files = [n for n in os.listdir(self.tmpdir) if ".corrupt." in n]
        self.assertEqual(corrupt_files, [])

    def test_load_base_corrupt_json_backs_up_warns_and_alerts(self):
        import io

        corrupt_payload = '{"bssids": {"aa:bb": truncated'
        with open(self.base_path, "w", encoding="utf-8") as f:
            f.write(corrupt_payload)

        pushed = []
        rf_watchdog.ha_push = lambda *args: pushed.append(args)
        stderr_buf = io.StringIO()

        with mock.patch("rf_watchdog.time.time", return_value=1700000123.4), \
             mock.patch("sys.stderr", stderr_buf):
            base, dirty = rf_watchdog.load_base(self.base_path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        self.assertFalse(os.path.exists(self.base_path))

        expected_backup = f"{self.base_path}.corrupt.1700000123"
        self.assertTrue(os.path.exists(expected_backup))
        with open(expected_backup, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), corrupt_payload)

        self.assertIn("WARNING", stderr_buf.getvalue())
        self.assertIn(expected_backup, stderr_buf.getvalue())
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0][0], "sensor.rfdeck_alert")
        self.assertEqual(pushed[0][1], "BASELINE_CORRUPT")
        self.assertEqual(pushed[0][2]["sev"], "HIGH")

        # Next run_cycle should surface the BASELINE_CORRUPT alert in watchdog_state.json without double HA push.
        base, alerts, _ = rf_watchdog.run_cycle(base, [], dirty=dirty)
        self.assertTrue(any(a.get("rule") == "BASELINE_CORRUPT" for a in alerts))
        alert_pushes = [p for p in pushed if p[0] == "sensor.rfdeck_alert"]
        self.assertEqual(len(alert_pushes), 1)
        with open(self.out_path, "r", encoding="utf-8") as f:
            out_state = json.load(f)
        self.assertTrue(any(a.get("rule") == "BASELINE_CORRUPT" for a in out_state["alerts"]))

    def test_load_base_corrupt_collision_and_rename_fallback(self):
        import io

        # Pre-create a backup for the same second to test collision suffixing.
        existing_backup = f"{self.base_path}.corrupt.1700000200"
        with open(existing_backup, "w", encoding="utf-8") as f:
            f.write("first-corrupt")
        with open(self.base_path, "w", encoding="utf-8") as f:
            f.write("{second-corrupt")

        stderr_buf = io.StringIO()
        with mock.patch("rf_watchdog.time.time", return_value=1700000200.9), \
             mock.patch("sys.stderr", stderr_buf):
            base, dirty = rf_watchdog.load_base(self.base_path)

        self.assertEqual(base, {"bssids": {}, "ssid_bss": {}})
        self.assertFalse(dirty)
        collision_backup = f"{self.base_path}.corrupt.1700000200.1"
        self.assertTrue(os.path.exists(collision_backup))
        with open(existing_backup, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "first-corrupt")
        with open(collision_backup, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{second-corrupt")

        # Test copy fallback when os.rename raises OSError.
        with open(self.base_path, "w", encoding="utf-8") as f:
            f.write("{third-corrupt")
        stderr_buf2 = io.StringIO()
        with mock.patch("rf_watchdog.time.time", return_value=1700000200.9), \
             mock.patch("rf_watchdog.os.rename", side_effect=OSError("EXDEV")), \
             mock.patch("sys.stderr", stderr_buf2):
            base, dirty = rf_watchdog.load_base(self.base_path)

        fallback_backup = f"{self.base_path}.corrupt.1700000200.2"
        self.assertTrue(os.path.exists(fallback_backup))
        with open(fallback_backup, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{third-corrupt")
        self.assertIn("WARNING", stderr_buf2.getvalue())

    def test_deck_server_baseline_action_fsyncs_wd_reset(self):
        import deck_server

        fsync_fds = []
        orig_fsync = os.fsync

        def tracked_fsync(fd):
            fsync_fds.append(fd)
            return orig_fsync(fd)

        orig_sent = deck_server.SENT
        deck_server.SENT = self.tmpdir
        try:
            with mock.patch.object(deck_server, "verify_auth_token", return_value=True), \
                 mock.patch.object(deck_server, "evt"), \
                 mock.patch("deck_server.os.fsync", side_effect=tracked_fsync):
                res = deck_server.do_action({"action": "baseline"}, auth_token="tok")
        finally:
            deck_server.SENT = orig_sent

        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(fsync_fds), 1)
        wd_reset_file = os.path.join(self.tmpdir, "wd_reset")
        self.assertTrue(os.path.exists(wd_reset_file))
        with open(wd_reset_file, "r", encoding="utf-8") as f:
            float(f.read().strip())


if __name__ == "__main__":
    unittest.main()
