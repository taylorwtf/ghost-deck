"""Unit and regression tests for wifiscan deduplication and wpa SCAN gating."""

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

import rf_collector


class _StopMainLoop(Exception):
    """Sentinel exception to exit rf_collector.main() after N iterations."""


class _CountingDB:
    """SQLite connection wrapper that counts execute() and commit() calls."""

    def __init__(self, inner):
        self._inner = inner
        self.executes = 0
        self.commits = 0
        self.rollbacks = 0

    def reset_counts(self):
        self.executes = 0
        self.commits = 0
        self.rollbacks = 0

    def execute(self, *args, **kwargs):
        self.executes += 1
        return self._inner.execute(*args, **kwargs)

    def commit(self):
        self.commits += 1
        return self._inner.commit()

    def rollback(self):
        self.rollbacks += 1
        return self._inner.rollback()


def _write_scan(path, ts, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"ts": ts, "rows": rows}, fh)


def _make_rows(count, rssi_base=-50):
    return [
        [
            f"LabAP_{i:02d}",
            f"aa:bb:cc:00:{i // 256:02x}:{i % 256:02x}",
            rssi_base - (i % 30),
            36,
            5180,
            "[WPA2-PSK-CCMP][ESS]",
        ]
        for i in range(count)
    ]


class TestWifiscanDeduplication(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_wifiscan_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.primary_path = os.path.join(self.tmpdir, "primary", "wifi_scan.json")
        self.secondary_path = os.path.join(self.tmpdir, "secondary", "wifi_scan.json")

        self._orig_db = rf_collector.DB
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        self._orig_last = rf_collector._LAST_WIFISCAN
        self._orig_hist_t = dict(rf_collector.HIST_T)

        rf_collector.DB = self.db_path
        rf_collector.WIFISCAN_PATHS = (self.primary_path, self.secondary_path)
        rf_collector._LAST_WIFISCAN = None
        rf_collector.HIST_T.clear()

        self.db = rf_collector.db_init()
        self.oui = {"AABBCC": "LabVendor"}

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector._LAST_WIFISCAN = self._orig_last
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_unchanged_snapshot_deduplicates_across_eight_cycles(self):
        spy_db = _CountingDB(self.db)
        ts1 = 1_750_000_000.0
        ts2 = ts1 + 10.0
        rows = _make_rows(80)

        # Initial sighting inserts into wifi table
        _write_scan(self.primary_path, ts1, rows)
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts1 + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(spy_db, self.oui, st))
        self.assertEqual(st, {"wifi": "LIVE", "wifi_networks": 80, "wifi_src": "wifiscan"})

        # Second distinct snapshot updates wifi rows and inserts 80 rssi_hist rows
        _write_scan(self.primary_path, ts2, rows)
        st = {}
        t_ingest = ts2 + 5.0
        with mock.patch.object(rf_collector.time, "time", return_value=t_ingest):
            self.assertTrue(rf_collector.wifiscan_poll(spy_db, self.oui, st))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 80)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 80)

        # Repeat 7 more 15s cycles (spanning +15s..+105s, past the 60s hist_add throttle)
        # on the exact same unchanged snapshot.
        spy_db.reset_counts()
        for cycle in range(1, 8):
            st = {}
            now = t_ingest + 15.0 * cycle
            with mock.patch.object(rf_collector.time, "time", return_value=now):
                ok = rf_collector.wifiscan_poll(spy_db, self.oui, st)
            self.assertTrue(ok)
            self.assertEqual(
                st,
                {"wifi": "LIVE", "wifi_networks": 80, "wifi_src": "wifiscan"},
            )

        self.assertEqual(spy_db.executes, 0)
        self.assertEqual(spy_db.commits, 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 80)
        distinct_last = self.db.execute("SELECT DISTINCT last FROM wifi").fetchall()
        self.assertEqual(distinct_last, [(t_ingest,)])

    def test_new_timestamp_and_backwards_clock_jump_reingest(self):
        ts1 = 1_750_000_000.0
        _write_scan(self.primary_path, ts1, _make_rows(2, rssi_base=-55))
        with mock.patch.object(rf_collector.time, "time", return_value=ts1 + 2.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Newer timestamp re-ingests with updated RSSI
        ts2 = ts1 + 70.0
        _write_scan(self.primary_path, ts2, _make_rows(2, rssi_base=-48))
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts2 + 2.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st["wifi_networks"], 2)
        rssi = self.db.execute(
            "SELECT rssi FROM wifi WHERE bssid=?", ("aa:bb:cc:00:00:00",)
        ).fetchone()[0]
        self.assertEqual(rssi, -48)

        # Backwards clock jump (e.g. before NTP sync): ts != cached_ts still ingests
        ts_back = ts1 + 20.0
        _write_scan(self.primary_path, ts_back, _make_rows(2, rssi_base=-42))
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts_back + 2.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st))
        rssi = self.db.execute(
            "SELECT rssi FROM wifi WHERE bssid=?", ("aa:bb:cc:00:00:00",)
        ).fetchone()[0]
        self.assertEqual(rssi, -42)

    def test_invalid_rows_and_failed_commit_do_not_cache(self):
        ts = 1_750_000_000.0
        _write_scan(
            self.primary_path,
            ts,
            [
                ["BadAP", "no_colon_bssid", -60, 1, 2412, "[ESS]"],
                ["ShortRow"],
            ],
        )
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts + 1.0):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st, {})
        self.assertIsNone(rf_collector._LAST_WIFISCAN)

        # Valid rows with failing commit must not cache the snapshot
        _write_scan(self.primary_path, ts, _make_rows(1, rssi_base=-51))

        class _FailingCommitDB:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def commit(self):
                raise sqlite3.OperationalError("database is locked")

        with (
            mock.patch.object(rf_collector.time, "time", return_value=ts + 2.0),
            self.assertRaises(sqlite3.OperationalError),
        ):
            rf_collector.wifiscan_poll(_FailingCommitDB(self.db), self.oui, {})
        self.db.rollback()
        self.assertIsNone(rf_collector._LAST_WIFISCAN)

        # Retry with healthy DB succeeds and caches
        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts + 3.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st))
        self.assertEqual(st, {"wifi": "LIVE", "wifi_networks": 1, "wifi_src": "wifiscan"})
        self.assertEqual(rf_collector._LAST_WIFISCAN, (self.primary_path, ts, 1))

    def test_candidate_path_switch_ingests_distinct_file_with_same_ts(self):
        ts = 1_750_000_000.0
        _write_scan(self.primary_path, ts, _make_rows(1))
        st1 = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts + 1.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st1))
        self.assertEqual(st1["wifi_networks"], 1)

        # Remove primary path and expose secondary path with the exact same ts
        os.unlink(self.primary_path)
        _write_scan(self.secondary_path, ts, _make_rows(3))
        st2 = {}
        with mock.patch.object(rf_collector.time, "time", return_value=ts + 5.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, st2))
        self.assertEqual(st2, {"wifi": "LIVE", "wifi_networks": 3, "wifi_src": "wifiscan"})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM wifi").fetchone()[0], 3)

    def test_stale_wifiscan_bypasses_cache_and_falls_back(self):
        ts = 1_750_000_000.0
        _write_scan(self.primary_path, ts, _make_rows(2))
        with mock.patch.object(rf_collector.time, "time", return_value=ts + 10.0):
            self.assertTrue(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # Past the 120s freshness window: must not return cached result
        stale_now = ts + 121.0
        with mock.patch.object(rf_collector.time, "time", return_value=stale_now):
            self.assertFalse(rf_collector.wifiscan_poll(self.db, self.oui, {}))

        # wifi_poll falls back to wpa("SCAN_RESULTS")
        scan_out = (
            "bssid / frequency / signal level / flags / ssid\n"
            "de:ad:be:ef:00:01\t5180\t-59\t[WPA2-PSK-CCMP][ESS]\tFallbackWpaAP\n"
        )
        st_wpa = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=stale_now),
            mock.patch.object(rf_collector, "wpa", return_value=scan_out) as mock_wpa,
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_wpa)
        mock_wpa.assert_called_once_with("SCAN_RESULTS")
        self.assertEqual(st_wpa["wifi"], "LIVE")
        self.assertEqual(st_wpa["wifi_networks"], 1)
        self.assertNotIn("wifi_src", st_wpa)

        # wifi_poll falls back to dumpsys_bss() when wpa fails
        st_dump = {}
        with (
            mock.patch.object(rf_collector.time, "time", return_value=stale_now),
            mock.patch.object(rf_collector, "wpa", return_value="ERR No such file"),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("de:ad:be:ef:00:02", 2437, -64, "FallbackDumpsysAP")],
            ),
        ):
            rf_collector.wifi_poll(self.db, self.oui, st_dump)
        self.assertEqual(st_dump["wifi"], "LIVE")
        self.assertEqual(st_dump["wifi_networks"], 1)
        self.assertEqual(st_dump["wifi_src"], "dumpsys")


class TestMainWpaScanGating(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_main_wifiscan_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.primary_path = os.path.join(self.tmpdir, "primary", "wifi_scan.json")
        self.secondary_path = os.path.join(self.tmpdir, "secondary", "wifi_scan.json")

        self._orig_db = rf_collector.DB
        self._orig_out = rf_collector.OUT
        self._orig_paths = rf_collector.WIFISCAN_PATHS
        self._orig_last = rf_collector._LAST_WIFISCAN
        self._orig_hist_t = dict(rf_collector.HIST_T)

        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.WIFISCAN_PATHS = (self.primary_path, self.secondary_path)
        rf_collector._LAST_WIFISCAN = None
        rf_collector.HIST_T.clear()

        self.db = rf_collector.db_init()

    def tearDown(self):
        self.db.close()
        rf_collector.DB = self._orig_db
        rf_collector.OUT = self._orig_out
        rf_collector.WIFISCAN_PATHS = self._orig_paths
        rf_collector._LAST_WIFISCAN = self._orig_last
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_main_gates_wpa_scan_when_wifiscan_active_and_resumes_when_stale(self):
        ts = 1_750_000_000.0
        _write_scan(self.primary_path, ts, _make_rows(3))

        # Cycles 1-3: fresh wifiscan (cycle 1 ingests, cycles 2-3 deduplicate).
        # Cycle 4: wifiscan turns stale (>120s), falling back to wpa_ctrl.
        cycle_times = [ts + 10.0, ts + 25.0, ts + 40.0, ts + 130.0]
        cycle_idx = 0
        wpa_calls_by_cycle = [[], [], [], []]
        written_states = []
        spy_db = _CountingDB(self.db)
        executes_per_cycle = []
        commits_per_cycle = []

        def _fake_time():
            return cycle_times[min(cycle_idx, len(cycle_times) - 1)]

        def _fake_wpa(cmd):
            wpa_calls_by_cycle[cycle_idx].append(cmd)
            if cmd == "SCAN_RESULTS":
                return (
                    "bssid / frequency / signal level / flags / ssid\n"
                    "11:22:33:44:55:66\t5180\t-55\t[WPA2-PSK-CCMP][ESS]\tFallbackAP\n"
                )
            return "OK"

        def _fake_sleep(_sec):
            nonlocal cycle_idx
            with open(self.out_path, "r", encoding="utf-8") as fh:
                written_states.append(json.load(fh))
            executes_per_cycle.append(spy_db.executes)
            commits_per_cycle.append(spy_db.commits)
            spy_db.reset_counts()
            cycle_idx += 1
            if cycle_idx >= len(cycle_times):
                raise _StopMainLoop()

        with (
            mock.patch.object(rf_collector, "db_init", return_value=spy_db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "ensure_socks_mount"),
            mock.patch.object(rf_collector.threading, "Thread"),
            mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.os.path, "exists", return_value=True),
            mock.patch.object(rf_collector.time, "time", side_effect=_fake_time),
            mock.patch.object(rf_collector.time, "monotonic", return_value=10.0),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_fake_sleep),
            self.assertRaises(_StopMainLoop),
        ):
            rf_collector.main()

        # Cycles 1-3: zero wpa calls; deck_state.json keeps wifiscan fields on all 3 cycles
        self.assertEqual(wpa_calls_by_cycle[0], [])
        self.assertEqual(wpa_calls_by_cycle[1], [])
        self.assertEqual(wpa_calls_by_cycle[2], [])
        for idx in range(3):
            self.assertEqual(written_states[idx]["wifi"], "LIVE")
            self.assertEqual(written_states[idx]["wifi_networks"], 3)
            self.assertEqual(written_states[idx]["wifi_src"], "wifiscan")

        # Cycle 1 writes to SQLite; cycles 2-3 do zero SQLite work
        self.assertGreater(executes_per_cycle[0], 0)
        self.assertEqual(commits_per_cycle[0], 1)
        self.assertEqual(executes_per_cycle[1], 0)
        self.assertEqual(commits_per_cycle[1], 0)
        self.assertEqual(executes_per_cycle[2], 0)
        self.assertEqual(commits_per_cycle[2], 0)

        # Cycle 4: stale wifiscan falls back to wpa SCAN_RESULTS and resumes wpa("SCAN")
        self.assertEqual(wpa_calls_by_cycle[3], ["SCAN_RESULTS", "SCAN"])
        self.assertEqual(written_states[3]["wifi"], "LIVE")
        self.assertEqual(written_states[3]["wifi_networks"], 1)
        self.assertNotIn("wifi_src", written_states[3])

    def test_main_calls_wpa_scan_when_dumpsys_fallback_active(self):
        wpa_calls = []

        def _fake_wpa(cmd):
            wpa_calls.append(cmd)
            return "ERR No such file"

        with (
            mock.patch.object(rf_collector, "db_init", return_value=self.db),
            mock.patch.object(rf_collector, "load_oui", return_value={}),
            mock.patch.object(rf_collector, "ensure_socks_mount"),
            mock.patch.object(rf_collector.threading, "Thread"),
            mock.patch.object(rf_collector, "wpa", side_effect=_fake_wpa),
            mock.patch.object(
                rf_collector,
                "dumpsys_bss",
                return_value=[("11:22:33:44:55:66", 2437, -60, "DumpsysAP")],
            ),
            mock.patch.object(rf_collector, "usb_poll"),
            mock.patch.object(rf_collector, "lte_poll"),
            mock.patch.object(rf_collector, "prune_db", return_value=True),
            mock.patch.object(rf_collector.os.path, "exists", return_value=True),
            mock.patch.object(rf_collector.time, "monotonic", return_value=10.0),
            mock.patch.object(rf_collector.time, "sleep", side_effect=_StopMainLoop()),
            self.assertRaises(_StopMainLoop),
        ):
            rf_collector.main()

        self.assertEqual(wpa_calls, ["SCAN_RESULTS", "SCAN"])
        with open(self.out_path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["wifi"], "LIVE")
        self.assertEqual(state["wifi_src"], "dumpsys")


if __name__ == "__main__":
    unittest.main()
