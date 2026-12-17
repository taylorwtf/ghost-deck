import json
import os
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


class TestRfWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="rf_watchdog_test_")
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")
        self.state_path = os.path.join(self.tmpdir.name, "deck_state.json")
        self.lte_state_path = os.path.join(self.tmpdir.name, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir.name, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir.name, "paging_obs.json")
        self.wd_reset_path = os.path.join(self.tmpdir.name, "wd_reset")
        self.base_path = os.path.join(self.tmpdir.name, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir.name, "watchdog_state.json")

        self._orig = {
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

        self.ha_patch = mock.patch.object(rf_watchdog, "ha_push")
        self.mock_ha_push = self.ha_patch.start()
        self.addCleanup(self.ha_patch.stop)

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()

    def _init_collector_schema(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
              cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
            CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT);
            CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL);
            """
        )
        conn.commit()
        return conn

    def test_cycle_one_watchlist_seen_uses_fresh_ts(self):
        t1 = 1_700_000_000.0
        conn = self._init_collector_schema()
        bssid = "aa:bb:cc:dd:ee:01"
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            (bssid, "TargetNet", 6, 2437, -55, "WPA2", "Vendor", t1 - 7200, t1 - 20),
        )
        conn.execute("INSERT INTO watch VALUES(?,?)", ("w:" + bssid, t1 - 7200))
        conn.commit()
        conn.close()

        base = {
            "bssids": {bssid: {"ssid": "TargetNet", "first": t1 - 7200}},
            "ssid_bss": {"TargetNet": [[bssid, 2437]]},
            "watch_state": {"w:" + bssid: {"last": t1 - 3600}},
        }
        alerts = []

        with mock.patch.object(rf_watchdog.time, "time", return_value=t1):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        wl_alerts = [a for a in alerts if a.get("rule") == "WATCHLIST_SEEN"]
        self.assertEqual(len(wl_alerts), 1)
        self.assertEqual(wl_alerts[0]["sev"], "HIGH")
        self.assertIn("w:" + bssid, wl_alerts[0]["msg"])

        conn = sqlite3.connect(self.db_path)
        ev_rows = conn.execute(
            "SELECT ts, src, kind, data FROM events WHERE kind='WATCHLIST_SEEN'"
        ).fetchall()
        conn.close()
        self.assertEqual(ev_rows, [(t1, "watch", "WATCHLIST_SEEN", "w:" + bssid)])

        # Verify cycle 2 uses a fresh timestamp rather than cycle 1's timestamp.
        t2 = t1 + 4000.0
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE wifi SET last=? WHERE bssid=?", (t2 - 15, bssid))
        conn.commit()
        conn.close()

        with mock.patch.object(rf_watchdog.time, "time", return_value=t2):
            base, alerts = rf_watchdog.run_cycle(base, alerts)

        conn = sqlite3.connect(self.db_path)
        ev_rows = conn.execute(
            "SELECT ts, kind FROM events WHERE kind='WATCHLIST_SEEN' ORDER BY ts"
        ).fetchall()
        conn.close()
        self.assertEqual(ev_rows, [(t1, "WATCHLIST_SEEN"), (t2, "WATCHLIST_SEEN")])

    def test_new_bssid_and_cell_reconfig_same_cycle_no_sqlite_lock(self):
        t1 = 1_700_001_000.0
        conn = self._init_collector_schema()
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("11:22:33:44:55:66", "CoffeeShop", 1, 2412, -62, "WPA2", "Vendor", t1, t1),
        )
        conn.commit()
        conn.close()

        old_mib = {"dl_bw": 50, "phich": "normal", "part_earfcn": 100}
        new_mib = {"dl_bw": 100, "phich": "extended", "part_earfcn": 200}
        with open(self.mib_obs_path, "w") as f:
            json.dump({"last": new_mib}, f)

        base = {"bssids": {}, "ssid_bss": {}, "mib": old_mib}
        alerts = []

        real_connect = sqlite3.connect
        connect_calls = []

        def tracked_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            return real_connect(*args, **kwargs)

        start = time.monotonic()
        with mock.patch.object(rf_watchdog.sqlite3, "connect", side_effect=tracked_connect):
            with mock.patch.object(rf_watchdog.time, "time", return_value=t1):
                base, alerts = rf_watchdog.run_cycle(base, alerts)
        elapsed = time.monotonic() - start

        # Must reuse a single SQLite connection with timeout=15 and not stall on a lock.
        self.assertEqual(len(connect_calls), 1)
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)
        self.assertLess(elapsed, 2.0)

        # Baseline MIB must be updated and both alerts recorded.
        self.assertEqual(base["mib"], new_mib)
        rules = [a.get("rule") for a in alerts]
        self.assertIn("NEW_BSSID", rules)
        self.assertIn("CELL_RECONFIG", rules)

        # Both events must be committed to rf.db.
        conn = sqlite3.connect(self.db_path)
        events = conn.execute("SELECT ts, src, kind, data FROM events ORDER BY kind").fetchall()
        conn.close()
        self.assertEqual(
            events,
            [
                (t1, "watchdog", "CELL_RECONFIG", json.dumps(new_mib)),
                (t1, "wifi", "NEW_BSSID", "11:22:33:44:55:66"),
            ],
        )

    def test_missing_rf_db_initializes_tables_cleanly(self):
        self.assertFalse(os.path.exists(self.db_path))
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        base, alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertTrue(os.path.exists(self.db_path))
        self.assertTrue(os.path.exists(self.out_path))
        self.assertTrue(os.path.exists(self.base_path))

        conn = sqlite3.connect(self.db_path)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        conn.close()
        self.assertTrue({"wifi", "events", "watch"}.issubset(tables))

    def test_empty_db_missing_wifi_table_recovers_cleanly(self):
        # Create an empty SQLite database with no tables.
        conn = sqlite3.connect(self.db_path)
        conn.close()

        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []
        base, alerts = rf_watchdog.run_cycle(base, alerts)

        conn = sqlite3.connect(self.db_path)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        conn.close()
        self.assertTrue({"wifi", "events", "watch"}.issubset(tables))
        self.assertTrue(os.path.exists(self.out_path))

    def test_missing_db_parent_dir_skips_cycle_without_crashing(self):
        rf_watchdog.DB = os.path.join(self.tmpdir.name, "nonexistent_dir", "rf.db")
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        new_base, new_alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertEqual(new_base, base)
        self.assertEqual(new_alerts, alerts)
        self.assertFalse(os.path.exists(self.out_path))

    def test_sqlite_operational_error_rolls_back_and_closes_db(self):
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

        conn = self._init_collector_schema()
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:11:22:33:44:55", "LockTest", 6, 2437, -50, "WPA2", "Vendor", 100.0, 100.0),
        )
        conn.commit()
        conn.close()

        wrapped = FailingCommitConn(sqlite3.connect(self.db_path, timeout=15))
        base = {"bssids": {}, "ssid_bss": {}}
        alerts = []

        with mock.patch.object(rf_watchdog.sqlite3, "connect", return_value=wrapped):
            new_base, new_alerts = rf_watchdog.run_cycle(base, alerts)

        self.assertTrue(wrapped.rolled_back)
        self.assertTrue(wrapped.closed)
        self.assertEqual(new_base, base)
        self.assertEqual(new_alerts, alerts)

        check = sqlite3.connect(self.db_path)
        count = check.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        check.close()
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
