#!/usr/bin/env python3
"""Unit tests for per-cycle SQLite write batching across all four ghost-deck daemons."""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402


class _SpyConnection:
    """SQLite connection wrapper that records SQL statements, executemany calls, and commits."""

    def __init__(self, real_conn, fail_on_commit=False):
        self._conn = real_conn
        self._fail_on_commit = fail_on_commit
        self.executed = []
        self.executemany_calls = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, *args):
        self.executed.append(sql)
        if self._fail_on_commit and sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("simulated commit failure")
        return self._conn.execute(sql, *args)

    def executemany(self, sql, seq):
        rows = list(seq)
        self.executemany_calls.append((sql, rows))
        return self._conn.executemany(sql, rows)

    def commit(self):
        self.commits += 1
        if self._fail_on_commit:
            raise sqlite3.OperationalError("simulated commit failure")
        return self._conn.commit()

    def rollback(self):
        self.rollbacks += 1
        return self._conn.rollback()

    def close(self):
        self.closed = True
        return self._conn.close()


class TestModemLogBatching(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="modem_log_batch_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.edge_dir = os.path.join(self.tmpdir, "edge")
        os.makedirs(self.edge_dir, exist_ok=True)
        self._orig_rfdb = modem_log.RFDB
        self._orig_edge = modem_log.EDGE
        self._orig_rings = modem_log.RING_DIRS
        modem_log.RFDB = self.db_path
        modem_log.EDGE = self.edge_dir
        modem_log.RING_DIRS = ()

    def tearDown(self):
        modem_log.RFDB = self._orig_rfdb
        modem_log.EDGE = self._orig_edge
        modem_log.RING_DIRS = self._orig_rings
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_startup_ddl_and_single_transaction_for_multi_event_cycle(self):
        # Startup creates events table once
        self.assertTrue(modem_log.ensure_events_table())

        # Pre-seed sib1 table so db_latest() returns a fresh SIB1 fact
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL, pci INT, earfcn INT, data TEXT)")
        conn.execute(
            "INSERT INTO sib1 VALUES(?,?,?,?)",
            (2000.0, 111, 2100, json.dumps({"cell_id": 42, "tac": 7, "mcc": "310", "mnc": "410"})),
        )
        conn.commit()
        conn.close()

        state = {
            "off": {},
            "cells_seen": {
                # Stale cell -> should emit modem_cell_gone
                "55:2100": {"last": 100.0, "recs": 2, "first": 50.0},
                "56:2150": {"last": 100.0, "recs": 1, "first": 50.0},
            },
            "last_sib1_ts": 0,
        }
        cells_new = {
            (101, 2100): {"ch": "BCCH_DLSCH", "recs": 3},
            (102, 1650): {"ch": "BCCH_BCH", "recs": 1},
        }

        write_spies = []
        real_connect = sqlite3.connect

        def spy_connect(path, *args, **kwargs):
            c = real_connect(path, *args, **kwargs)
            if not kwargs.get("uri"):
                spy = _SpyConnection(c)
                write_spies.append(spy)
                return spy
            return c

        out_buf = io.StringIO()
        with mock.patch.object(modem_log, "scan_ring_dirs", return_value=(cells_new, None)), \
             mock.patch.object(modem_log.sqlite3, "connect", side_effect=spy_connect):
            changes = modem_log.run_cycle(state, out_buf, now_ts=2500.0)

        # 2 new cells + 2 gone cells + 1 sib1 = 5 events in ONE transaction
        self.assertEqual(changes, 5)
        self.assertEqual(len(write_spies), 1)
        spy = write_spies[0]
        self.assertTrue(spy.closed)
        self.assertEqual(spy.executed.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(spy.executed.count("COMMIT"), 1)
        self.assertEqual(
            [sql for sql in spy.executed if "CREATE TABLE" in sql.upper()],
            [],
        )
        self.assertEqual(len(spy.executemany_calls), 1)
        _, rows = spy.executemany_calls[0]
        self.assertEqual(len(rows), 5)

        conn = sqlite3.connect(self.db_path)
        try:
            kinds = [r[0] for r in conn.execute("SELECT kind FROM events ORDER BY rowid").fetchall()]
            self.assertEqual(
                sorted(kinds),
                ["modem_cell_gone", "modem_cell_gone", "modem_cell_new", "modem_cell_new", "modem_sib1"],
            )
        finally:
            conn.close()

        # Quiet cycle opens zero write connections
        write_spies.clear()
        with mock.patch.object(modem_log, "scan_ring_dirs", return_value=({}, None)), \
             mock.patch.object(modem_log.sqlite3, "connect", side_effect=spy_connect):
            changes2 = modem_log.run_cycle(state, out_buf, now_ts=2530.0)
        self.assertEqual(changes2, 0)
        self.assertEqual(len(write_spies), 0)

    def test_commit_failure_rolls_back_and_logs_without_crashing(self):
        self.assertTrue(modem_log.ensure_events_table())
        spies = []
        real_connect = sqlite3.connect

        def failing_connect(*args, **kwargs):
            spy = _SpyConnection(real_connect(*args, **kwargs), fail_on_commit=True)
            spies.append(spy)
            return spy

        err_buf = io.StringIO()
        with mock.patch.object(modem_log.sqlite3, "connect", side_effect=failing_connect), \
             redirect_stderr(err_buf):
            ok = modem_log.evts_insert_batch([
                (1000.0, "modem_log", "modem_cell_new", "{}"),
                (1000.0, "modem_log", "modem_sib1", "{}"),
            ])

        self.assertFalse(ok)
        self.assertEqual(len(spies), 1)
        self.assertIn("ROLLBACK", spies[0].executed)
        self.assertTrue(spies[0].closed)
        self.assertIn("db write error", err_buf.getvalue())

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        finally:
            conn.close()


class TestGnssLogBatching(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="gnss_log_batch_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = gnss_log.RFDB
        gnss_log.RFDB = self.db_path

    def tearDown(self):
        gnss_log.RFDB = self._orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    MULTI_PROVIDER_DUMPSYS = (
        "Last Known Locations:\n"
        "  gps: Location[provider=gps lat=37.7749 lon=-122.4194 alt=15.0 speed=0.0 accuracy=5.0 time=2026-12-20 11:00:00]\n"
        "  network: Location[provider=network lat=37.7750 lon=-122.4195 alt=20.0 speed=0.0 accuracy=25.0 time=2026-12-20 11:00:01]\n"
        "Geofences:\n"
    )

    def test_multi_provider_cycle_uses_single_transaction_and_updates_n_fix(self):
        self.assertTrue(gnss_log.ensure_gnss_table())

        spies = []
        real_connect = sqlite3.connect

        def spy_connect(*args, **kwargs):
            spy = _SpyConnection(real_connect(*args, **kwargs))
            spies.append(spy)
            return spy

        out_buf = io.StringIO()
        with mock.patch.object(gnss_log, "dumpsys_location", return_value=self.MULTI_PROVIDER_DUMPSYS), \
             mock.patch.object(gnss_log.sqlite3, "connect", side_effect=spy_connect):
            _, _, added_fix, added_nofix = gnss_log.run_cycle(out_buf, None, 0.0, now_ts=1700000000.0)

        self.assertEqual(added_fix, 2)
        self.assertEqual(added_nofix, 0)
        self.assertEqual(len(spies), 1)
        spy = spies[0]
        self.assertTrue(spy.closed)
        self.assertEqual(spy.executed.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(spy.executed.count("COMMIT"), 1)
        self.assertEqual([s for s in spy.executed if "CREATE TABLE" in s.upper()], [])
        self.assertEqual(len(spy.executemany_calls), 1)
        self.assertEqual(len(spy.executemany_calls[0][1]), 2)

        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT ts, lat, lon, alt, sats, cn0 FROM gnss ORDER BY rowid").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], (1700000000.0, 37.7749, -122.4194, 15.0, None, None))
            self.assertEqual(rows[1], (1700000000.0, 37.7750, -122.4195, 20.0, None, None))
        finally:
            conn.close()

    def test_commit_failure_rolls_back_and_does_not_increment_n_fix(self):
        self.assertTrue(gnss_log.ensure_gnss_table())

        spies = []
        real_connect = sqlite3.connect

        def failing_connect(*args, **kwargs):
            spy = _SpyConnection(real_connect(*args, **kwargs), fail_on_commit=True)
            spies.append(spy)
            return spy

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.object(gnss_log, "dumpsys_location", return_value=self.MULTI_PROVIDER_DUMPSYS), \
             mock.patch.object(gnss_log.sqlite3, "connect", side_effect=failing_connect), \
             redirect_stderr(err_buf):
            _, _, added_fix, added_nofix = gnss_log.run_cycle(out_buf, None, 0.0, now_ts=1700000000.0)

        self.assertEqual(added_fix, 0)
        self.assertEqual(added_nofix, 0)
        self.assertEqual(len(spies), 1)
        self.assertIn("ROLLBACK", spies[0].executed)
        self.assertTrue(spies[0].closed)
        self.assertIn("db write error", err_buf.getvalue())

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gnss").fetchone()[0], 0)
        finally:
            conn.close()


class TestRfCollectorBatchingAndUsbState(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_batch_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.scan_path = os.path.join(self.tmpdir, "wifi_scan.json")
        self._orig_db = rf_collector.DB
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        rf_collector.DB = self.db_path
        rf_collector.WIFISCAN_PATHS = (self.scan_path,)
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        rf_collector._SDR_SEEN.clear()
        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        rf_collector._SDR_SEEN.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_usb_tree(self, devices):
        usb_dir = os.path.join(self.tmpdir, "usb")
        if os.path.exists(usb_dir):
            shutil.rmtree(usb_dir)
        os.makedirs(usb_dir, exist_ok=True)
        paths = []
        for idx, (vid, pid) in enumerate(devices):
            dev_dir = os.path.join(usb_dir, f"dev{idx}")
            os.makedirs(dev_dir, exist_ok=True)
            vpath = os.path.join(dev_dir, "idVendor")
            ppath = os.path.join(dev_dir, "idProduct")
            with open(vpath, "w", encoding="utf-8") as fh:
                fh.write(vid + "\n")
            with open(ppath, "w", encoding="utf-8") as fh:
                fh.write(pid + "\n")
            paths.append(vpath)
        return paths

    def test_usb_poll_deduplicates_across_cycles_and_resets_on_disconnect(self):
        spy_db = _SpyConnection(self.db)
        dev_paths = self._make_usb_tree([("0bda", "2838")])

        def fake_glob(pattern):
            if "idVendor" in pattern:
                return dev_paths
            return []

        # Cycles 1..5 with fresh per-cycle st dict: only 1 insert + 1 commit total
        with mock.patch.object(rf_collector.glob, "glob", side_effect=fake_glob):
            for _ in range(5):
                st = {"ts": "2026-12-20T11:00:00"}
                rf_collector.usb_poll(spy_db, st)
                self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
                self.assertEqual([k for k in st if k.startswith("_sdr_")], [])

        self.assertEqual(spy_db.commits, 1)
        rows = self.db.execute("SELECT src, kind, data FROM events").fetchall()
        self.assertEqual(rows, [("usb", "rtl_sdr_present", "0bda:2838")])

        # Disconnect clears state
        dev_paths = self._make_usb_tree([])
        with mock.patch.object(rf_collector.glob, "glob", side_effect=fake_glob):
            st = {}
            rf_collector.usb_poll(spy_db, st)
            self.assertEqual(st["rtl_sdr"], "STANDBY_NOT_PRESENT")
        self.assertEqual(spy_db.commits, 1)

        # Reconnect logs one more rtl_sdr_present
        dev_paths = self._make_usb_tree([("0bda", "2838")])
        with mock.patch.object(rf_collector.glob, "glob", side_effect=fake_glob):
            st = {}
            rf_collector.usb_poll(spy_db, st)
            self.assertEqual(st["rtl_sdr"], "PRESENT_NO_KERNEL_DRIVER")
            self.assertEqual([k for k in st if k.startswith("_sdr_")], [])
        self.assertEqual(spy_db.commits, 2)
        rows = self.db.execute("SELECT src, kind, data FROM events").fetchall()
        self.assertEqual(len(rows), 2)

    def test_wifi_poll_all_paths_use_upsert_without_per_bssid_select(self):
        t0 = 1_750_000_000.0
        spy_db = _SpyConnection(self.db)

        # 1. wpa_supplicant path: insert 3 new BSSIDs, then update them 65s later
        scan_1 = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:00:00:01\t2412\t-55\t[WPA2-PSK-CCMP][ESS]\tNet1\n"
            "aa:bb:cc:00:00:02\t2437\t-60\t[WPA2-PSK-CCMP][ESS]\tNet2\n"
            "aa:bb:cc:00:00:03\t5180\t-50\t[WPA2-PSK-CCMP][ESS]\tNet3\n"
        )
        scan_2 = scan_1.replace("-55", "-51").replace("-60", "-58").replace("-50", "-47")

        with mock.patch.object(rf_collector, "wpa", return_value=scan_1), \
             mock.patch.object(rf_collector.time, "time", return_value=t0):
            rf_collector.wifi_poll(spy_db, self.oui, {})

        with mock.patch.object(rf_collector, "wpa", return_value=scan_2), \
             mock.patch.object(rf_collector.time, "time", return_value=t0 + 65.0):
            rf_collector.wifi_poll(spy_db, self.oui, {})

        # Verify no per-BSSID SELECT first FROM wifi queries ran
        per_bssid_selects = [
            sql for sql in spy_db.executed if "SELECT first FROM wifi" in sql
        ]
        self.assertEqual(per_bssid_selects, [])
        upsert_calls = [
            sql for sql, _ in spy_db.executemany_calls if "ON CONFLICT(bssid) DO UPDATE" in sql
        ]
        self.assertEqual(len(upsert_calls), 2)

        # Verify first preserved, last & rssi updated, new_bss logged once per BSSID, hist_add called twice
        row1 = self.db.execute(
            "SELECT rssi, first, last, cipher, vendor FROM wifi WHERE bssid=?",
            ("aa:bb:cc:00:00:01",),
        ).fetchone()
        self.assertEqual(row1, (-51, t0, t0 + 65.0, "[WPA2-PSK-CCMP][ESS]", "LabVendor"))
        new_bss_events = self.db.execute("SELECT data FROM events WHERE kind='new_bss'").fetchall()
        self.assertEqual(len(new_bss_events), 3)
        hist1 = self.db.execute(
            "SELECT v FROM rssi_hist WHERE key=? ORDER BY ts", ("w:aa:bb:cc:00:00:01",)
        ).fetchall()
        self.assertEqual(hist1, [(-55.0,), (-51.0,)])

        # 2. dumpsys path: updates existing BSSID without clobbering cipher/vendor, inserts new BSSID
        spy_db.executed.clear()
        spy_db.executemany_calls.clear()
        dumpsys_rows = [
            ("aa:bb:cc:00:00:01", 2412, -45, "Net1"),
            ("aa:bb:cc:00:00:04", 2462, -62, "Net4"),
        ]
        with mock.patch.object(rf_collector, "wpa", return_value="ERR unavailable"), \
             mock.patch.object(rf_collector, "dumpsys_bss", return_value=dumpsys_rows), \
             mock.patch.object(rf_collector.time, "time", return_value=t0 + 130.0):
            st = {}
            rf_collector.wifi_poll(spy_db, self.oui, st)

        self.assertEqual(st["wifi_src"], "dumpsys")
        self.assertEqual([s for s in spy_db.executed if "SELECT first FROM wifi" in s], [])
        self.assertTrue(any("ON CONFLICT(bssid) DO UPDATE" in sql for sql, _ in spy_db.executemany_calls))
        # Existing BSSID keeps its real cipher & vendor
        row1_after = self.db.execute(
            "SELECT rssi, first, last, cipher, vendor FROM wifi WHERE bssid=?",
            ("aa:bb:cc:00:00:01",),
        ).fetchone()
        self.assertEqual(row1_after, (-45, t0, t0 + 130.0, "[WPA2-PSK-CCMP][ESS]", "LabVendor"))
        # Only Net4 emitted a new_bss event
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='new_bss'").fetchone()[0], 4)

        # 3. wifiscan_poll path: also uses ON CONFLICT(bssid) DO UPDATE without per-BSSID SELECT
        spy_db.executed.clear()
        spy_db.executemany_calls.clear()
        scan_ts = t0 + 200.0
        with open(self.scan_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": scan_ts,
                    "rows": [
                        ["Net1", "aa:bb:cc:00:00:01", -42, 1, 2412, "[WPA3]"],
                        ["Net5", "aa:bb:cc:00:00:05", -68, 11, 2462, "[ESS]"],
                    ],
                },
                fh,
            )
        with mock.patch.object(rf_collector.time, "time", return_value=scan_ts + 1.0):
            st = {}
            rf_collector.wifi_poll(spy_db, self.oui, st)
        self.assertEqual(st["wifi_src"], "wifiscan")
        self.assertEqual([s for s in spy_db.executed if "SELECT first FROM wifi" in s], [])
        self.assertTrue(any("ON CONFLICT(bssid) DO UPDATE" in sql for sql, _ in spy_db.executemany_calls))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE kind='new_bss'").fetchone()[0], 5)


class TestRfWatchdogSingleCommit(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_watchdog_batch_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "deck_state.json")
        self.base_path = os.path.join(self.tmpdir, "watchdog.json")
        self.out_path = os.path.join(self.tmpdir, "watchdog_state.json")
        self.wd_reset_path = os.path.join(self.tmpdir, "wd_reset")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.mib_obs_path = os.path.join(self.tmpdir, "mib_obs.json")
        self.paging_obs_path = os.path.join(self.tmpdir, "paging_obs.json")

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS wifi "
            "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.commit()
        conn.close()

        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)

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

    def tearDown(self):
        for k, v in self._orig_attrs.items():
            setattr(rf_watchdog, k, v)
        rf_watchdog.ALERT_T.clear()
        rf_watchdog.ALERT_T.update(self._orig_alert_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_multiple_watchlist_and_cell_reconfig_commit_once_on_single_connection(self):
        now_ts = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                ("aa:11:22:33:44:01", "W1", 1, 2412, -55, "WPA2", "V", now_ts - 5000, now_ts - 10),
                ("aa:11:22:33:44:02", "W2", 6, 2437, -58, "WPA2", "V", now_ts - 5000, now_ts - 15),
                ("aa:11:22:33:44:03", "W3", 11, 2462, -61, "WPA2", "V", now_ts - 5000, now_ts - 20),
            ],
        )
        conn.executemany(
            "INSERT INTO watch VALUES(?,?)",
            [
                ("w:aa:11:22:33:44:01", now_ts - 5000),
                ("w:aa:11:22:33:44:02", now_ts - 5000),
                ("w:aa:11:22:33:44:03", now_ts - 5000),
            ],
        )
        conn.commit()
        conn.close()

        with open(self.mib_obs_path, "w", encoding="utf-8") as fh:
            json.dump({"last": {"dl_bw": 100, "phich": 2, "part_earfcn": 2100}}, fh)

        base = {
            "bssids": {
                "aa:11:22:33:44:01": {"ssid": "W1", "first": now_ts - 5000},
                "aa:11:22:33:44:02": {"ssid": "W2", "first": now_ts - 5000},
                "aa:11:22:33:44:03": {"ssid": "W3", "first": now_ts - 5000},
            },
            "ssid_bss": {
                "W1": {"aa:11:22:33:44:01": 2412},
                "W2": {"aa:11:22:33:44:02": 2437},
                "W3": {"aa:11:22:33:44:03": 2462},
            },
            "watch_state": {
                "w:aa:11:22:33:44:01": {"last": now_ts - 3000},
                "w:aa:11:22:33:44:02": {"last": now_ts - 3000},
                "w:aa:11:22:33:44:03": {"last": now_ts - 3000},
            },
            "mib": {"dl_bw": 50, "phich": 1, "part_earfcn": 2100},
        }

        spies = []
        real_connect = sqlite3.connect

        def spy_connect(*args, **kwargs):
            spy = _SpyConnection(real_connect(*args, **kwargs))
            spies.append(spy)
            return spy

        with mock.patch.object(rf_watchdog.sqlite3, "connect", side_effect=spy_connect):
            base, alerts, wrote = rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertTrue(wrote)
        # Exactly ONE connection (no nested db2) and ONE commit at cycle end
        self.assertEqual(len(spies), 1)
        self.assertEqual(spies[0].commits, 1)
        self.assertTrue(spies[0].closed)

        conn = sqlite3.connect(self.db_path)
        try:
            wl_rows = conn.execute("SELECT data FROM events WHERE kind='WATCHLIST_SEEN'").fetchall()
            reconfig_rows = conn.execute("SELECT data FROM events WHERE kind='CELL_RECONFIG'").fetchall()
            self.assertEqual(len(wl_rows), 3)
            self.assertEqual(len(reconfig_rows), 1)
            self.assertEqual(json.loads(reconfig_rows[0][0])["dl_bw"], 100)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
