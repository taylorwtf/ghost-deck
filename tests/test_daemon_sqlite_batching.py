#!/usr/bin/env python3
"""Unit tests for per-cycle SQLite write batching across all four ghost-deck daemons."""

import io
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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402


class _SpyConnection:
    """Wraps a real sqlite3.Connection to record SQL statements and commits."""

    def __init__(self, conn, fail_on_sql=None):
        self._conn = conn
        self._fail_on_sql = fail_on_sql
        self.executed = []
        self.executemany_calls = []
        self.commits = 0
        self.rollbacks = 0

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, *args):
        sql_s = str(sql).strip()
        self.executed.append(sql_s)
        if sql_s.upper() == "COMMIT":
            self.commits += 1
        elif sql_s.upper() == "ROLLBACK":
            self.rollbacks += 1
        if self._fail_on_sql and self._fail_on_sql in sql_s:
            raise sqlite3.OperationalError("simulated failure on " + self._fail_on_sql)
        return self._conn.execute(sql, *args)

    def executemany(self, sql, seq):
        sql_s = str(sql).strip()
        rows = list(seq)
        self.executemany_calls.append((sql_s, len(rows)))
        if self._fail_on_sql and self._fail_on_sql in sql_s:
            raise sqlite3.OperationalError("simulated failure on " + self._fail_on_sql)
        return self._conn.executemany(sql, rows)

    def commit(self):
        self.commits += 1
        return self._conn.commit()

    def rollback(self):
        self.rollbacks += 1
        return self._conn.rollback()

    def close(self):
        return self._conn.close()


class _StopLoop(Exception):
    pass


class _MemoryWriter:
    def __init__(self):
        self.records = []

    def write_record(self, rec):
        self.records.append(dict(rec))


class TestModemLogBatching(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="modem_batch_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.edge_dir = os.path.join(self.tmpdir, "edge")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.edge_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        self._orig_ensured = modem_log._ENSURED_EVENTS_DB
        modem_log._ENSURED_EVENTS_DB = None

        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)")
        conn.executemany(
            "INSERT INTO sib1 VALUES(?,?,?,?)",
            [
                (1000.0, 11, 1650, json.dumps({"cell_id": 101, "tac": 1, "mcc": "310", "mnc": "410"})),
                (1001.0, 12, 2000, json.dumps({"cell_id": 102, "tac": 2, "mcc": "310", "mnc": "410"})),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        modem_log._ENSURED_EVENTS_DB = self._orig_ensured
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_single_cycle_batches_cell_new_cell_gone_and_sib1_with_zero_ddl(self):
        with mock.patch.object(modem_log, "RFDB", self.db_path):
            self.assertTrue(modem_log.ensure_events_table())

        spies = []
        real_open = modem_log._open_rfdb

        def spy_open():
            spy = _SpyConnection(real_open())
            spies.append(spy)
            return spy

        state = {
            "off": {},
            "cells_seen": {
                "50:1650": {"last": 100.0, "recs": 2, "first": 100.0},
                "51:2000": {"last": 100.0, "recs": 3, "first": 100.0},
            },
        }
        cells_new = {
            (10, 1650): {"ch": "BCCH_BCH", "recs": 4},
            (20, 5110): {"ch": "BCCH_DL_SCH", "recs": 2},
        }
        t0 = 100.0 + modem_log.GONE_AFTER_S + 50.0
        buf = io.StringIO()

        with (
            mock.patch.object(modem_log, "RFDB", self.db_path),
            mock.patch.object(modem_log, "EDGE", self.edge_dir),
            mock.patch.object(modem_log, "RING_DIRS", (self.ring_dir,)),
            mock.patch.object(modem_log, "scan_ring_dirs", return_value=(cells_new, None)),
            mock.patch.object(modem_log, "_open_rfdb", side_effect=spy_open),
        ):
            changes = modem_log.run_cycle(state, buf, t0=t0)

        self.assertEqual(changes, 6)
        self.assertEqual(len(spies), 1, "expected exactly one SQLite write connection per cycle")
        spy = spies[0]
        self.assertEqual(spy.executed.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(spy.commits, 1)
        self.assertFalse(
            any("CREATE TABLE" in s.upper() for s in spy.executed),
            f"unexpected per-cycle DDL: {spy.executed}",
        )
        self.assertEqual(len(spy.executemany_calls), 1)
        self.assertEqual(spy.executemany_calls[0][1], 6)

        conn = sqlite3.connect(self.db_path)
        kinds = [r[0] for r in conn.execute("SELECT kind FROM events ORDER BY rowid").fetchall()]
        conn.close()
        self.assertEqual(
            kinds,
            [
                "modem_cell_new",
                "modem_cell_new",
                "modem_cell_gone",
                "modem_cell_gone",
                "modem_sib1",
                "modem_sib1",
            ],
        )

    def test_failed_batch_rolls_back_cleanly_without_crashing(self):
        with mock.patch.object(modem_log, "RFDB", self.db_path):
            self.assertTrue(modem_log.ensure_events_table())

        spies = []
        real_open = modem_log._open_rfdb

        def failing_open():
            spy = _SpyConnection(real_open(), fail_on_sql="INSERT INTO events")
            spies.append(spy)
            return spy

        err_buf = io.StringIO()
        with (
            mock.patch.object(modem_log, "RFDB", self.db_path),
            mock.patch.object(modem_log, "_open_rfdb", side_effect=failing_open),
            mock.patch.object(modem_log.sys, "stderr", err_buf),
        ):
            ok = modem_log.evts_insert_batch([
                ("modem_cell_new", {"pci": 1}),
                ("modem_cell_gone", {"pci": 2}),
            ])

        self.assertFalse(ok)
        self.assertEqual(len(spies), 1)
        self.assertEqual(spies[0].rollbacks, 1)
        self.assertEqual(spies[0].commits, 0)
        self.assertIn("evts_insert_batch error", err_buf.getvalue())

        conn = sqlite3.connect(self.db_path)
        cnt = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        conn.close()
        self.assertEqual(cnt, 0)


class TestGnssLogBatching(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="gnss_batch_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_ensured = gnss_log._ENSURED_GNSS_DB
        gnss_log._ENSURED_GNSS_DB = None

    def tearDown(self):
        gnss_log._ENSURED_GNSS_DB = self._orig_ensured
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_single_cycle_multiple_providers_uses_one_transaction_and_updates_n_fix(self):
        dump = (
            "  Last Known Locations:\n"
            "    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s alt=10.5]\n"
            "    network: Location[network 37.422100,-122.084200 acc=20.0 et=+8s]\n"
            "    fused: Location[fused 37.422050,-122.084100 acc=8.0 et=+9s alt=11.0]\n"
        )
        writer = _MemoryWriter()
        spies = []
        real_open = gnss_log._open_rfdb

        def spy_open():
            spy = _SpyConnection(real_open())
            spies.append(spy)
            return spy

        # Run 2 cycles: cycle 1 inserts 3 fixes in one tx; cycle 2 is 700s later to trigger heartbeat
        # with no new fixes so we can inspect n_fix=3 in heartbeat output.
        clock = [1000.0, 1000.0, 1000.0, 1000.0, 1700.0, 1700.0, 1700.0, 1700.0]
        clock_idx = [0]

        def fake_time():
            idx = min(clock_idx[0], len(clock) - 1)
            val = clock[idx]
            clock_idx[0] += 1
            return val

        cycle_outputs = [dump, ""]
        cycle_idx = [0]

        def fake_dumpsys():
            out = cycle_outputs[cycle_idx[0]]
            cycle_idx[0] += 1
            return out

        def fake_sleep(_dur):
            if cycle_idx[0] >= len(cycle_outputs):
                raise _StopLoop()

        out_buf = io.StringIO()
        with (
            mock.patch.object(gnss_log, "RFDB", self.db_path),
            mock.patch.object(gnss_log, "acquire_lock", return_value=object()),
            mock.patch.object(gnss_log, "open_log_writer", return_value=writer),
            mock.patch.object(gnss_log, "dumpsys_location", side_effect=fake_dumpsys),
            mock.patch.object(gnss_log, "_open_rfdb", side_effect=spy_open),
            mock.patch.object(gnss_log.time, "time", side_effect=fake_time),
            mock.patch.object(gnss_log.time, "sleep", side_effect=fake_sleep),
            mock.patch.object(gnss_log.sys, "stdout", out_buf),
            self.assertRaises(_StopLoop),
        ):
            gnss_log.main()

        # Spy 0 = startup ensure_gnss_table(), Spy 1 = batched db_insert_fixes() for all 3 providers
        self.assertEqual(len(spies), 2)
        startup_spy, cycle_spy = spies
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS gnss" in s for s in startup_spy.executed))

        self.assertEqual(cycle_spy.executed.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(cycle_spy.commits, 1)
        self.assertFalse(any("CREATE TABLE" in s.upper() for s in cycle_spy.executed))
        self.assertEqual(len(cycle_spy.executemany_calls), 1)
        self.assertEqual(cycle_spy.executemany_calls[0][1], 3)

        self.assertIn("fixes=3", out_buf.getvalue())

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT lat, lon, alt FROM gnss ORDER BY rowid").fetchall()
        conn.close()
        self.assertEqual(len(rows), 3)

    def test_failed_batch_rolls_back_and_does_not_increment_n_fix(self):
        with mock.patch.object(gnss_log, "RFDB", self.db_path):
            self.assertTrue(gnss_log.ensure_gnss_table())

        dump = (
            "  Last Known Locations:\n"
            "    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s]\n"
            "    network: Location[network 37.422100,-122.084200 acc=20.0 et=+8s]\n"
        )
        writer = _MemoryWriter()
        spies = []
        real_open = gnss_log._open_rfdb

        def failing_open():
            spy = _SpyConnection(real_open(), fail_on_sql="INSERT INTO gnss")
            spies.append(spy)
            return spy

        # Trigger heartbeat on cycle 1 by advancing time past HEARTBEAT_S after cycle body
        times = iter([1000.0, 1000.0, 1000.0, 1000.0, 1700.0, 1700.0])

        def fake_time():
            return next(times, 1700.0)

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            mock.patch.object(gnss_log, "RFDB", self.db_path),
            mock.patch.object(gnss_log, "acquire_lock", return_value=object()),
            mock.patch.object(gnss_log, "open_log_writer", return_value=writer),
            mock.patch.object(gnss_log, "dumpsys_location", return_value=dump),
            mock.patch.object(gnss_log, "_open_rfdb", side_effect=failing_open),
            mock.patch.object(gnss_log.time, "time", side_effect=fake_time),
            mock.patch.object(gnss_log.time, "sleep", side_effect=_StopLoop()),
            mock.patch.object(gnss_log.sys, "stdout", out_buf),
            mock.patch.object(gnss_log.sys, "stderr", err_buf),
            self.assertRaises(_StopLoop),
        ):
            gnss_log.main()

        # Spy 0 = startup ensure_gnss_table(), Spy 1 = failing db_insert_fixes()
        self.assertEqual(len(spies), 2)
        self.assertEqual(spies[1].rollbacks, 1)
        self.assertEqual(spies[1].commits, 0)
        self.assertIn("fixes=0", out_buf.getvalue())
        self.assertIn("db_insert_fixes error", err_buf.getvalue())

        conn = sqlite3.connect(self.db_path)
        cnt = conn.execute("SELECT COUNT(*) FROM gnss").fetchone()[0]
        conn.close()
        self.assertEqual(cnt, 0)


class TestRfCollectorWifiUpsertBatching(unittest.TestCase):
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
        self.raw_db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.raw_db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector.HIST_T.clear()
        rf_collector.WIFISCAN_LAST.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_wpa_path_uses_on_conflict_without_per_bssid_select_first(self):
        scan_1 = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:00:00:01\t2412\t-60\t[WPA2-PSK-CCMP][ESS]\tAlpha\n"
            "aa:bb:cc:00:00:02\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tBeta\n"
            "aa:bb:cc:00:00:03\t2437\t-70\t[ESS]\tGamma\n"
        )
        scan_2 = (
            "bssid / frequency / signal level / flags / ssid\n"
            "aa:bb:cc:00:00:01\t2412\t-52\t[WPA2-PSK-CCMP][ESS]\tAlpha\n"
            "aa:bb:cc:00:00:02\t5180\t-49\t[WPA2-PSK-CCMP][ESS]\tBeta\n"
            "aa:bb:cc:00:00:04\t5200\t-61\t[WPA2-PSK-CCMP][ESS]\tDelta\n"
        )
        t1 = 1_750_000_000.0
        spy1 = _SpyConnection(self.raw_db)
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value=scan_1),
            mock.patch.object(rf_collector.time, "time", return_value=t1),
        ):
            rf_collector.wifi_poll(spy1, self.oui, {})

        self.assertFalse(any("SELECT first FROM wifi" in s for s in spy1.executed))
        self.assertTrue(
            any("ON CONFLICT(node_id,bssid) DO UPDATE" in sql for sql, _ in spy1.executemany_calls)
        )
        self.assertEqual(spy1.commits, 1)

        # Second scan >=60s later updates existing BSSIDs (preserving first) and adds Delta
        spy2 = _SpyConnection(self.raw_db)
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value=scan_2),
            mock.patch.object(rf_collector.time, "time", return_value=t1 + 65.0),
        ):
            rf_collector.wifi_poll(spy2, self.oui, {})

        self.assertFalse(any("SELECT first FROM wifi" in s for s in spy2.executed))
        self.assertEqual(spy2.commits, 1)

        rows = {
            r[0]: r[1:]
            for r in self.raw_db.execute(
                "SELECT bssid, rssi, first, last FROM wifi"
            ).fetchall()
        }
        self.assertEqual(rows["aa:bb:cc:00:00:01"], (-52, t1, t1 + 65.0))
        self.assertEqual(rows["aa:bb:cc:00:00:02"], (-49, t1, t1 + 65.0))
        self.assertEqual(rows["aa:bb:cc:00:00:04"], (-61, t1 + 65.0, t1 + 65.0))

        evts = [
            r[0]
            for r in self.raw_db.execute(
                "SELECT data FROM events WHERE kind='new_bss' ORDER BY rowid"
            ).fetchall()
        ]
        self.assertEqual(
            evts,
            [
                "aa:bb:cc:00:00:01 Alpha",
                "aa:bb:cc:00:00:02 Beta",
                "aa:bb:cc:00:00:03 Gamma",
                "aa:bb:cc:00:00:04 Delta",
            ],
        )

        # hist_add recorded both t1 and t1+65 for existing BSSIDs
        h1 = [
            r[0]
            for r in self.raw_db.execute(
                "SELECT v FROM rssi_hist WHERE key='w:aa:bb:cc:00:00:01' ORDER BY ts"
            ).fetchall()
        ]
        self.assertEqual(h1, [-60.0, -52.0])

    def test_dumpsys_and_wifiscan_paths_use_on_conflict_and_preserve_cipher(self):
        t0 = 1_750_000_000.0
        with open(self.scan_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "ts": t0,
                    "rows": [
                        ["NetA", "aa:bb:cc:11:22:01", -62, 6, 2437, "[WPA2-PSK-CCMP][ESS]"],
                        ["NetA", "AA:BB:CC:11:22:01", -58, 6, 2437, "[WPA2-PSK-CCMP][ESS]"],
                    ],
                },
                fh,
            )
        spy_ws = _SpyConnection(self.raw_db)
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 2.0):
            self.assertTrue(rf_collector.wifiscan_poll(spy_ws, self.oui, {}))

        self.assertFalse(any("SELECT first FROM wifi" in s for s in spy_ws.executed))
        self.assertTrue(
            any("ON CONFLICT(node_id,bssid) DO UPDATE" in sql for sql, _ in spy_ws.executemany_calls)
        )
        # Duplicate BSSID in same scan must produce only one new_bss event
        evts = self.raw_db.execute("SELECT data FROM events WHERE kind='new_bss'").fetchall()
        self.assertEqual(evts, [("aa:bb:cc:11:22:01 NetA",)])

        # Dumpsys fallback updates rssi/last while preserving cipher and first
        spy_ds = _SpyConnection(self.raw_db)
        with (
            mock.patch.object(rf_collector, "wifiscan_poll", return_value=False),
            mock.patch.object(rf_collector, "wpa", return_value="ERR no socket"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[
                    ("aa:bb:cc:11:22:01", 2437, -50, "NetA"),
                    ("aa:bb:cc:11:22:02", 5180, -64, "NetB"),
                ],
            ),
            mock.patch.object(rf_collector.time, "time", return_value=t0 + 70.0),
        ):
            rf_collector.wifi_poll(spy_ds, self.oui, {})

        self.assertFalse(any("SELECT first FROM wifi" in s for s in spy_ds.executed))
        self.assertTrue(
            any("ON CONFLICT(node_id,bssid) DO UPDATE" in sql for sql, _ in spy_ds.executemany_calls)
        )
        row_a = self.raw_db.execute(
            "SELECT rssi, cipher, first, last FROM wifi WHERE bssid='aa:bb:cc:11:22:01'"
        ).fetchone()
        self.assertEqual(row_a, (-50, "[WPA2-PSK-CCMP][ESS]", t0, t0 + 70.0))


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

        with mock.patch.object(rf_collector, "DB", self.db_path):
            conn = rf_collector.db_init()
        conn.close()

        self._orig_attrs = {
            k: getattr(rf_watchdog, k)
            for k in (
                "DB", "STATE", "BASE", "OUT", "ALERTS_JSONL", "WD_RESET",
                "LTE_STATE", "MIB_OBS", "PAGING_OBS", "ha_push", "_hb",
            )
        }
        self._orig_alert_t = dict(rf_watchdog.ALERT_T)

        rf_watchdog.DB = self.db_path
        rf_watchdog.STATE = self.state_path
        rf_watchdog.BASE = self.base_path
        rf_watchdog.OUT = self.out_path
        rf_watchdog.ALERTS_JSONL = os.path.join(self.tmpdir, "alerts.jsonl")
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

    def test_multiple_watchlist_seen_and_cell_reconfig_commit_once_on_single_connection(self):
        now = 1_750_000_000.0
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) VALUES(?,?,?,?,?,?,?,?,?)",
            [
                ("aa:bb:cc:00:00:01", "W1", 6, 2437, -55, "WPA2", "", now - 5000, now - 10),
                ("aa:bb:cc:00:00:02", "W2", 36, 5180, -60, "WPA2", "", now - 5000, now - 10),
            ],
        )
        conn.executemany(
            "INSERT INTO watch(key,ts) VALUES(?,?)",
            [("w:aa:bb:cc:00:00:01", now - 4000), ("w:aa:bb:cc:00:00:02", now - 4000)],
        )
        conn.commit()
        conn.close()

        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({}, fh)
        with open(self.mib_obs_path, "w", encoding="utf-8") as fh:
            json.dump({"last": {"dl_bw": 100, "phich": "normal", "part_earfcn": 1650}}, fh)

        base = {
            "bssids": {
                "aa:bb:cc:00:00:01": {"ssid": "W1", "first": now - 5000},
                "aa:bb:cc:00:00:02": {"ssid": "W2", "first": now - 5000},
            },
            "ssid_bss": {"W1": {"aa:bb:cc:00:00:01": 2437}, "W2": {"aa:bb:cc:00:00:02": 5180}},
            "watch_state": {
                "w:aa:bb:cc:00:00:01": {"last": now - 3600},
                "w:aa:bb:cc:00:00:02": {"last": now - 3600},
            },
            "mib": {"dl_bw": 50, "phich": "normal", "part_earfcn": 1650},
        }

        spies = []
        real_open = rf_watchdog._open_db

        def spy_open(path=None):
            spy = _SpyConnection(real_open(path))
            spies.append(spy)
            return spy

        with (
            mock.patch.object(rf_watchdog, "_open_db", side_effect=spy_open),
            mock.patch.object(rf_watchdog.time, "time", return_value=now),
        ):
            rf_watchdog.run_cycle(base, [], dirty=False)

        self.assertEqual(len(spies), 1, "expected single SQLite connection in run_cycle")
        self.assertEqual(spies[0].commits, 1, "expected single db.commit() in run_cycle")

        conn = sqlite3.connect(self.db_path)
        kinds = [r[0] for r in conn.execute("SELECT kind FROM events ORDER BY rowid").fetchall()]
        conn.close()
        self.assertEqual(kinds.count("WATCHLIST_SEEN"), 2)
        self.assertEqual(kinds.count("CELL_RECONFIG"), 1)


if __name__ == "__main__":
    unittest.main()
