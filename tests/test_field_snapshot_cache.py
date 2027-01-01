#!/usr/bin/env python3
"""Regression tests for SQLite rssi_hist 1-minute aggregation and /api/field SWR snapshot cache."""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_field_wal_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (ts REAL, key TEXT, v INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT)")
    conn.commit()
    return conn


def _init_fleet_field_wal_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL, "
        "node_id TEXT NOT NULL DEFAULT 'local', "
        "PRIMARY KEY(node_id, bssid))"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (ts REAL, key TEXT, v INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT)")
    conn.commit()
    return conn


class TestFieldSqlAggregation(unittest.TestCase):
    """Verify 1-minute SQLite aggregation parity and error/edge-case handling in field_bundle()."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_field_sql_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path
        deck_server.invalidate_field_cache()

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.invalidate_field_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_minute_aggregation_max_case_normalization_and_unmapped_skip(self):
        conn = _init_field_wal_db(self.db_path)
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:01"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid, "MappedAP", 6, 2437, -55, "WPA2", "Vendor", now - 7200, now),
        )
        # Anchor cleanly inside 4 distinct minutes well inside the 24h window.
        base = now - 600
        # Minute 0: multiple samples including uppercase/whitespace variant -> max is -48
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 1, "w:" + bssid, -72))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 10, "w: " + bssid.upper() + " ", -48))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 20, "w:" + bssid, -61))
        # Minute 1: max is -55
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 65, "w:" + bssid, -65))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 75, "w:" + bssid, -55))
        # Minute 2: max is -60
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 125, "w:" + bssid, -60))
        # Out-of-window samples (older than 24h and in the future) must be ignored
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (now - 86400 - 120, "w:" + bssid, -30))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (now + 120, "w:" + bssid, -30))
        # Unmapped wifi and BLE keys should be skipped cleanly
        for i in range(5):
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + i * 60, "w:ff:ee:dd:cc:bb:aa", -50))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + i * 60, "b:11:22:33:44:55:66", -50))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertEqual(list(by_key.keys()), ["w:" + bssid])
        row = by_key["w:" + bssid]["row"]
        self.assertEqual(len(row), 1440)
        decoded = [ord(ch) - 143 for ch in row if ch != " "]
        self.assertEqual(decoded, [-48, -55, -60])

    def test_lte_c_pci_fallback_preserved(self):
        conn = _init_field_wal_db(self.db_path)
        now = time.time()
        base = now - 600
        # LTE cells without rsrp/rssi should fall back to c:<pci> in rssi_hist
        for idx, rssi_pair in enumerate(((-90, -78), (-85, -70), (-82, -74))):
            ts_a = base + idx * 60 + 2
            ts_b = base + idx * 60 + 15
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (ts_a, "c:101", rssi_pair[0]))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (ts_b, "c:101", rssi_pair[1]))
            conn.execute(
                "INSERT INTO cells VALUES (?,?,?)",
                (ts_a, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100}])),
            )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("L:101:2100", by_key)
        self.assertNotIn("c:101", by_key)
        self.assertEqual(by_key["L:101:2100"]["ck"], "c:101")
        decoded = [ord(ch) - 143 for ch in by_key["L:101:2100"]["row"] if ch != " "]
        self.assertEqual(decoded, [-78, -70, -74])

    def test_null_non_numeric_and_non_finite_rssi_values_handled(self):
        conn = _init_field_wal_db(self.db_path)
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:02"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid, "DirtyRssiAP", 1, 2412, -60, "WPA2", "Vendor", now - 3600, now),
        )
        base = now - 600
        # 3 valid minutes plus NULL, text, blob, and non-finite infinity rows
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 5, "w:" + bssid, None))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 6, "w:" + bssid, "not-a-number"))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 7, "w:" + bssid, b"\x01\x02"))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 8, "w:" + bssid, -62))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 65, "w:" + bssid, -58.5))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + 125, "w:" + bssid, -54))
        # Non-finite infinity in its own minute must be discarded by math.isfinite()
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,1e999)", (base + 185, "w:" + bssid))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,-1e999)", (base + 245, "w:" + bssid))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("w:" + bssid, by_key)
        decoded = [ord(ch) - 143 for ch in by_key["w:" + bssid]["row"] if ch != " "]
        self.assertEqual(decoded, [-62, -58, -54])

    def test_sqlite_database_error_returns_empty_bundle(self):
        with open(self.db_path, "wb") as fh:
            fh.write(b"not a valid sqlite database header")

        bundle = deck_server.field_bundle()
        self.assertEqual(bundle["mins"], 1440)
        self.assertEqual(bundle["keys"], [])
        self.assertEqual(bundle["evts"], [])
        self.assertEqual(bundle["watch"], [])
        self.assertAlmostEqual(bundle["t1"] - bundle["t0"], 1440 * 60, delta=1.0)

    def test_fleet_wifi_metadata_prefers_newest_timestamp_and_resolves_events(self):
        conn = _init_fleet_field_wal_db(self.db_path)
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:11"
        # Fresh node-a row vs stale node-z row (inserted after node-a so PK/rowid order puts node-z last)
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid, "Corp5G", 36, 5180, -52, "WPA2", "Vendor", now - 3600, now - 10, "node-a"),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid, "", 1, 2412, -70, "WPA2", "Vendor", now - 7200, now - 1800, "node-z"),
        )
        # Also add a node with NULL last timestamp to verify COALESCE(last, 0) sorts it after dated rows
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid, "NullLastAP", 11, 2462, -80, "WPA2", "Vendor", now - 7200, None, "node-null"),
        )
        base = now - 600
        for idx in range(3):
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + idx * 60 + 5, "w:" + bssid, -55 + idx))
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (now - 120, "watchdog", "NEW_BSSID", f"{bssid.upper()} Corp5G"),
        )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("w:" + bssid, by_key)
        self.assertEqual(by_key["w:" + bssid]["mhz"], 5180.0)
        self.assertEqual(by_key["w:" + bssid]["label"], "Corp5G")

        wifi_evts = [ev for ev in bundle["evts"] if ev.get("k") == "w:" + bssid]
        self.assertEqual(len(wifi_evts), 1)
        self.assertEqual(wifi_evts[0]["mhz"], 5180.0)
        self.assertEqual(wifi_evts[0]["layer"], "wifi")

    def test_fleet_wifi_metadata_empty_newest_ssid_and_bssid_fallback(self):
        conn = _init_fleet_field_wal_db(self.db_path)
        now = time.time()
        bssid_fallback = "aa:bb:cc:dd:ee:22"
        bssid_hidden = "aa:bb:cc:dd:ee:23"
        # Newest row has empty SSID and 5180 MHz; older row has non-empty SSID and 2412 MHz
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_fallback, "", 36, 5180, -54, "WPA2", "Vendor", now - 3600, now - 5, "node-a"),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_fallback, "LegacyCorp", 1, 2412, -68, "WPA2", "Vendor", now - 7200, now - 900, "node-b"),
        )
        # All rows have empty/NULL SSID -> label falls back to normalized BSSID (without "w:" prefix)
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_hidden.upper(), "", 6, 2437, -60, "WPA2", "Vendor", now - 3600, now - 5, "node-a"),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_hidden, None, 1, 2412, -65, "WPA2", "Vendor", now - 7200, now - 600, "node-b"),
        )
        base = now - 600
        for idx in range(3):
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + idx * 60 + 5, "w:" + bssid_fallback, -58))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + idx * 60 + 5, "w:" + bssid_hidden, -62))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertEqual(by_key["w:" + bssid_fallback]["mhz"], 5180.0)
        self.assertEqual(by_key["w:" + bssid_fallback]["label"], "LegacyCorp")
        self.assertEqual(by_key["w:" + bssid_hidden]["mhz"], 2437.0)
        self.assertEqual(by_key["w:" + bssid_hidden]["label"], bssid_hidden)

    def test_fleet_wifi_metadata_missing_newest_mhz_fallback_and_unmapped_exclusion(self):
        conn = _init_fleet_field_wal_db(self.db_path)
        now = time.time()
        bssid_null_mhz = "aa:bb:cc:dd:ee:33"
        bssid_zero_mhz = "aa:bb:cc:dd:ee:34"
        bssid_no_mhz = "aa:bb:cc:dd:ee:35"
        # Newest row has NULL mhz + fresh SSID; older row has valid 5220 MHz + older SSID
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_null_mhz, "FreshSSID", 44, None, -50, "WPA2", "Vendor", now - 3600, now - 5, "node-a"),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_null_mhz, "StaleSSID", 44, 5220, -65, "WPA2", "Vendor", now - 7200, now - 900, "node-b"),
        )
        # Newest row has 0 mhz; older row has valid 5745 MHz
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_zero_mhz, "ZeroMhzNew", 149, 0, -52, "WPA2", "Vendor", now - 3600, now - 5, "node-a"),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_zero_mhz, "ZeroMhzOld", 149, 5745, -66, "WPA2", "Vendor", now - 7200, now - 900, "node-b"),
        )
        # BSSID with no valid mhz on any row must be ignored in keys and events
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_no_mhz, "NoFreqAP", 0, None, -60, "WPA2", "Vendor", now - 3600, now - 5, "node-a"),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bssid_no_mhz, "NoFreqAP", 0, 0, -62, "WPA2", "Vendor", now - 7200, now - 900, "node-b"),
        )
        base = now - 600
        for idx in range(3):
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + idx * 60 + 5, "w:" + bssid_null_mhz, -56))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + idx * 60 + 5, "w:" + bssid_zero_mhz, -57))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (base + idx * 60 + 5, "w:" + bssid_no_mhz, -58))
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (now - 100, "watchdog", "WATCHLIST_SEEN", bssid_null_mhz),
        )
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (now - 90, "watchdog", "NEW_BSSID", bssid_no_mhz),
        )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertEqual(by_key["w:" + bssid_null_mhz]["mhz"], 5220.0)
        self.assertEqual(by_key["w:" + bssid_null_mhz]["label"], "FreshSSID")
        self.assertEqual(by_key["w:" + bssid_zero_mhz]["mhz"], 5745.0)
        self.assertEqual(by_key["w:" + bssid_zero_mhz]["label"], "ZeroMhzNew")
        self.assertNotIn("w:" + bssid_no_mhz, by_key)

        evts_by_key = {ev.get("k"): ev for ev in bundle["evts"]}
        self.assertIn("w:" + bssid_null_mhz, evts_by_key)
        self.assertEqual(evts_by_key["w:" + bssid_null_mhz]["mhz"], 5220.0)
        self.assertNotIn("w:" + bssid_no_mhz, evts_by_key)


class TestFieldSnapshotCacheAndHttp(unittest.TestCase):
    """Verify SWR snapshot cache, single-flight dedup, invalidation, and /api/field ETag/304."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_field_cache_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        conn = _init_field_wal_db(self.db_path)
        now = time.time()
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:10", "CacheAP", 6, 2437, -55, "WPA2", "Vendor", now - 3600, now),
        )
        for i in range(4):
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                (now - 300 + i * 60, "w:aa:bb:cc:dd:ee:10", -60 + i),
            )
        conn.commit()
        conn.close()

        self.token = "field-cache-token-0123456789abcdef012345"
        self._orig = {
            "RFDB": deck_server.RFDB,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "FIELD_CACHE_TTL": deck_server.FIELD_CACHE_TTL,
            "FIELD_WINDOW_MAX_AGE": deck_server.FIELD_WINDOW_MAX_AGE,
            "field_bundle": deck_server.field_bundle,
            "evt": deck_server.evt,
        }
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.evt = lambda *args, **kwargs: None
        deck_server.invalidate_field_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_field_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_single_flight_dedup_on_cold_cache(self):
        build_count = 0
        build_lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()

        def slow_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
                n = build_count
            entered.set()
            release.wait(timeout=2.0)
            return {"t0": 0, "t1": 86400, "mins": 1440, "keys": [], "evts": [], "watch": [f"seq:{n}"]}

        deck_server.field_bundle = slow_bundle

        results = [None] * 5
        errors = []

        def worker(idx):
            try:
                results[idx] = deck_server.get_field_snapshot()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for th in threads:
            th.start()
        self.assertTrue(entered.wait(timeout=2.0))
        time.sleep(0.02)
        release.set()
        for th in threads:
            th.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertEqual(build_count, 1)
        for res in results:
            self.assertEqual(res, results[0])

    def test_swr_unchanged_db_and_dirty_background_refresh(self):
        deck_server.FIELD_CACHE_TTL = 0.02
        build_count = 0
        build_lock = threading.Lock()
        lock_held_during_build = []
        refresh_started = threading.Event()
        refresh_done = threading.Event()

        def tracked_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
                n = build_count
            acquired = deck_server._FIELD_CACHE_LOCK.acquire(blocking=False)
            lock_held_during_build.append(not acquired)
            if acquired:
                deck_server._FIELD_CACHE_LOCK.release()
            if n >= 2:
                refresh_started.set()
                time.sleep(0.05)
                refresh_done.set()
            return {"t0": 0, "t1": 86400, "mins": 1440, "keys": [], "evts": [], "watch": [f"v{n}"]}

        deck_server.field_bundle = tracked_bundle

        # Cold build
        warm_payload, warm_etag = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(warm_payload.decode("utf-8"))["watch"], ["v1"])
        self.assertEqual(build_count, 1)

        # Wait past TTL without mutating DB -> fingerprint matches -> no rebuild
        time.sleep(0.03)
        same_payload, same_etag = deck_server.get_field_snapshot()
        self.assertEqual((same_payload, same_etag), (warm_payload, warm_etag))
        self.assertEqual(build_count, 1)

        # Wait past TTL and mutate rf.db so WAL/db stat fingerprint changes
        time.sleep(0.03)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:10", time.time()))
        conn.commit()
        conn.close()

        # Concurrent stale callers return immediately without blocking on 50ms refresh
        barrier = threading.Barrier(4)
        latencies_ms = [None] * 4
        results = [None] * 4
        errors = []

        def caller(idx):
            try:
                barrier.wait(timeout=2.0)
                t0 = time.perf_counter()
                results[idx] = deck_server.get_field_snapshot()
                latencies_ms[idx] = (time.perf_counter() - t0) * 1000.0
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=caller, args=(i,)) for i in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=2.0)

        self.assertEqual(errors, [])
        for idx, lat in enumerate(latencies_ms):
            self.assertLess(lat, 20.0, f"Caller {idx} blocked {lat:.2f}ms on warm stale cache")
            self.assertEqual(results[idx], (warm_payload, warm_etag))

        self.assertTrue(refresh_started.wait(timeout=1.0))
        self.assertTrue(refresh_done.wait(timeout=2.0))

        deadline = time.monotonic() + 1.0
        refreshed_watch = None
        while time.monotonic() < deadline:
            payload, _ = deck_server.get_field_snapshot()
            refreshed_watch = json.loads(payload.decode("utf-8"))["watch"]
            if refreshed_watch == ["v2"]:
                break
            time.sleep(0.005)

        self.assertEqual(refreshed_watch, ["v2"])
        self.assertEqual(build_count, 2)
        self.assertEqual(lock_held_during_build, [False, False])

    def test_self_wal_touch_does_not_trigger_redundant_refresh(self):
        # Verify _field_only_self_wal_touch accepts 0-byte WAL creation and SHM change
        fp_before = ((100, 4096, 1), None, None)
        fp_after_wal0_shm = ((100, 4096, 1), (101, 0, 2), (101, 32768, 3))
        self.assertTrue(deck_server._field_only_self_wal_touch(fp_before, fp_after_wal0_shm))
        # Non-empty WAL growth or main DB change must NOT be treated as self-touch
        fp_after_wal_write = ((100, 4096, 1), (101, 4128, 2), (101, 32768, 3))
        self.assertFalse(deck_server._field_only_self_wal_touch(fp_before, fp_after_wal_write))
        fp_after_db_write = ((105, 8192, 1), None, None)
        self.assertFalse(deck_server._field_only_self_wal_touch(fp_before, fp_after_db_write))

    def test_invalidate_prevents_stale_inflight_refresh_from_repopulating(self):
        deck_server.FIELD_CACHE_TTL = 0.01
        refresh_started = threading.Event()
        allow_finish = threading.Event()
        call_num = 0

        def controlled_bundle():
            nonlocal call_num
            call_num += 1
            n = call_num
            if n == 2:
                refresh_started.set()
                allow_finish.wait(timeout=2.0)
            return {"t0": 0, "t1": 86400, "mins": 1440, "keys": [], "evts": [], "watch": [f"gen{n}"]}

        deck_server.field_bundle = controlled_bundle

        # Warm build (n=1)
        p1, _ = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p1.decode("utf-8"))["watch"], ["gen1"])

        # Expire TTL and dirty DB to trigger background refresh (n=2)
        time.sleep(0.02)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:10", time.time()))
        conn.commit()
        conn.close()

        stale_p, _ = deck_server.get_field_snapshot()
        self.assertEqual(stale_p, p1)
        self.assertTrue(refresh_started.wait(timeout=1.0))

        # Invalidate while n=2 is still running, then let n=2 finish
        deck_server.invalidate_field_cache()
        allow_finish.set()
        time.sleep(0.05)

        # Next call must rebuild fresh (n=3) instead of serving discarded n=2
        p3, _ = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p3.decode("utf-8"))["watch"], ["gen3"])

    def test_watch_actions_and_fleet_ingest_invalidate_field_cache(self):
        deck_server.FIELD_CACHE_TTL = 60.0

        # Populate warm cache
        p1, etag1 = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p1.decode("utf-8"))["watch"], [])

        # watch_add must invalidate cache immediately
        res_add = deck_server.do_action(
            {"action": "watch_add", "key": "w:aa:bb:cc:dd:ee:10"},
            auth_token=self.token,
        )
        self.assertTrue(res_add["ok"])
        p2, etag2 = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p2.decode("utf-8"))["watch"], ["w:aa:bb:cc:dd:ee:10"])
        self.assertNotEqual(etag2, etag1)

        # watch_del must invalidate cache immediately
        res_del = deck_server.do_action(
            {"action": "watch_del", "key": "w:aa:bb:cc:dd:ee:10"},
            auth_token=self.token,
        )
        self.assertTrue(res_del["ok"])
        p3, etag3 = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p3.decode("utf-8"))["watch"], [])
        self.assertNotEqual(etag3, etag2)

        # fleet_ingest must invalidate cache immediately
        gen_before = deck_server._FIELD_CACHE["generation"]
        now = time.time()
        ingest_res = deck_server.fleet_ingest(
            {
                "node_id": "scout-01",
                "role": "scout",
                "ts": now,
                "tables": {
                    "wifi": [
                        {
                            "bssid": "11:22:33:44:55:66",
                            "ssid": "ScoutAP",
                            "chan": 1,
                            "mhz": 2412,
                            "rssi": -52,
                            "cipher": "WPA2",
                            "vendor": "Vendor",
                            "first": now - 60,
                            "last": now,
                        }
                    ]
                },
            }
        )
        self.assertTrue(ingest_res["ok"])
        self.assertGreater(deck_server._FIELD_CACHE["generation"], gen_before)
        self.assertIsNone(deck_server._FIELD_CACHE["payload_bytes"])

    def test_http_api_field_etag_and_304_not_modified(self):
        deck_server.FIELD_CACHE_TTL = 60.0
        server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request_field(headers=None):
            req_headers = {"X-Deck-Token": self.token}
            if headers:
                req_headers.update(headers)
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/field", headers=req_headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read(), dict(resp.headers.items())
            except urllib.error.HTTPError as err:
                body = err.read()
                hdrs = dict(err.headers.items())
                err.close()
                return err.code, body, hdrs

        try:
            # First GET returns 200 OK + quoted SHA-256 ETag (excluding volatile t0/t1) + Cache-Control: private, no-cache
            status1, body1, hdrs1 = request_field()
            self.assertEqual(status1, 200)
            self.assertEqual(hdrs1.get("Cache-Control"), "private, no-cache")
            etag1 = hdrs1.get("ETag")
            self.assertIsNotNone(etag1)
            parsed1 = json.loads(body1.decode("utf-8"))
            stable1 = {k: v for k, v in parsed1.items() if k not in ("t0", "t1")}
            expected_etag = f'"{hashlib.sha256(json.dumps(stable1, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}"'
            self.assertEqual(etag1, expected_etag)
            self.assertEqual(len(parsed1["keys"]), 1)
            self.assertEqual(parsed1["keys"][0]["k"], "w:aa:bb:cc:dd:ee:10")

            # Conditional GET with matching ETag returns 304 Not Modified + ETag + Cache-Control: private, no-cache + empty body
            status2, body2, hdrs2 = request_field({"If-None-Match": etag1})
            self.assertEqual(status2, 304)
            self.assertEqual(body2, b"")
            self.assertEqual(hdrs2.get("ETag"), etag1)
            self.assertEqual(hdrs2.get("Cache-Control"), "private, no-cache")

            # Weak ETag form also matches
            status3, body3, hdrs3 = request_field({"If-None-Match": f"W/{etag1}"})
            self.assertEqual(status3, 304)
            self.assertEqual(body3, b"")
            self.assertEqual(hdrs3.get("ETag"), etag1)
            self.assertEqual(hdrs3.get("Cache-Control"), "private, no-cache")

            # Non-matching ETag returns 200 OK with cached body
            status4, body4, hdrs4 = request_field({"If-None-Match": '"deadbeef"'})
            self.assertEqual(status4, 200)
            self.assertEqual(body4, body1)
            self.assertEqual(hdrs4.get("ETag"), etag1)
            self.assertEqual(hdrs4.get("Cache-Control"), "private, no-cache")

            # Mutating watchlist invalidates cache -> old ETag returns 200 OK with updated watch + new ETag
            deck_server.do_action(
                {"action": "watch_add", "key": "w:aa:bb:cc:dd:ee:10"},
                auth_token=self.token,
            )
            status5, body5, hdrs5 = request_field({"If-None-Match": etag1})
            self.assertEqual(status5, 200)
            self.assertEqual(hdrs5.get("Cache-Control"), "private, no-cache")
            etag5 = hdrs5.get("ETag")
            self.assertNotEqual(etag5, etag1)
            parsed5 = json.loads(body5.decode("utf-8"))
            stable5 = {k: v for k, v in parsed5.items() if k not in ("t0", "t1")}
            self.assertEqual(
                etag5,
                f'"{hashlib.sha256(json.dumps(stable5, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}"',
            )
            self.assertEqual(parsed5["watch"], ["w:aa:bb:cc:dd:ee:10"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cold_lock_error_returns_503_and_recovers_without_poisoning(self):
        deck_server.FIELD_CACHE_TTL = 60.0
        server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request_field():
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/field",
                headers={"X-Deck-Token": self.token},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read(), dict(resp.headers.items())
            except urllib.error.HTTPError as err:
                body = err.read()
                hdrs = dict(err.headers.items())
                err.close()
                return err.code, body, hdrs

        try:
            with mock.patch.object(
                deck_server,
                "s2_db",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                with self.assertLogs("deck_server", level="WARNING") as cm:
                    status1, body1, hdrs1 = request_field()

            self.assertEqual(status1, 503)
            self.assertEqual(hdrs1.get("Cache-Control"), "no-store")
            self.assertEqual(
                json.loads(body1.decode("utf-8")),
                {"error": "field database temporarily unavailable"},
            )
            self.assertTrue(any("/api/field" in msg for msg in cm.output))
            self.assertIsNone(deck_server._FIELD_CACHE["payload_bytes"])

            # Once lock clears, next request succeeds with real data (no poisoned cache)
            status2, body2, hdrs2 = request_field()
            self.assertEqual(status2, 200)
            self.assertEqual(hdrs2.get("Cache-Control"), "private, no-cache")
            parsed2 = json.loads(body2.decode("utf-8"))
            self.assertEqual(len(parsed2["keys"]), 1)
            self.assertEqual(parsed2["keys"][0]["k"], "w:aa:bb:cc:dd:ee:10")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_empty_uninitialized_db_returns_200_empty_bundle(self):
        empty_db = os.path.join(self.tmpdir, "empty_rf.db")
        sqlite3.connect(empty_db).close()
        deck_server.RFDB = empty_db
        deck_server.invalidate_field_cache()

        server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/field",
                headers={"X-Deck-Token": self.token},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = resp.status
                body = resp.read()
                hdrs = dict(resp.headers.items())
            self.assertEqual(status, 200)
            self.assertEqual(hdrs.get("Cache-Control"), "private, no-cache")
            parsed = json.loads(body.decode("utf-8"))
            self.assertEqual(parsed["keys"], [])
            self.assertEqual(parsed["evts"], [])
            self.assertEqual(parsed["watch"], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_warm_background_lock_error_retains_last_good_snapshot(self):
        deck_server.FIELD_CACHE_TTL = 0.02

        warm_payload, warm_etag = deck_server.get_field_snapshot()
        warm_parsed = json.loads(warm_payload.decode("utf-8"))
        self.assertEqual(len(warm_parsed["keys"]), 1)
        self.assertEqual(warm_parsed["watch"], [])

        # Expire TTL and dirty rf.db to force a background refresh
        time.sleep(0.03)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:10", time.time()))
        conn.commit()
        conn.close()

        lock_hit = threading.Event()

        def failing_s2_db():
            lock_hit.set()
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(deck_server, "s2_db", side_effect=failing_s2_db):
            with self.assertLogs("deck_server", level="ERROR"):
                stale_payload, stale_etag = deck_server.get_field_snapshot()
                self.assertEqual((stale_payload, stale_etag), (warm_payload, warm_etag))
                self.assertTrue(lock_hit.wait(timeout=1.0))
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    with deck_server._FIELD_CACHE_LOCK:
                        if not deck_server._FIELD_CACHE["refreshing"]:
                            break
                    time.sleep(0.005)

        # Warm snapshot must still be intact (not overwritten with empty error payload)
        with deck_server._FIELD_CACHE_LOCK:
            self.assertEqual(deck_server._FIELD_CACHE["payload_bytes"], warm_payload)
            self.assertEqual(deck_server._FIELD_CACHE["etag"], warm_etag)

        # After lock clears, next call triggers background refresh that updates cache
        after_payload, after_etag = deck_server.get_field_snapshot()
        self.assertEqual((after_payload, after_etag), (warm_payload, warm_etag))
        deadline = time.monotonic() + 1.0
        refreshed = None
        while time.monotonic() < deadline:
            cur_payload, _ = deck_server.get_field_snapshot()
            cur_parsed = json.loads(cur_payload.decode("utf-8"))
            if cur_parsed["watch"] == ["w:aa:bb:cc:dd:ee:10"]:
                refreshed = cur_parsed
                break
            time.sleep(0.005)
        self.assertIsNotNone(refreshed)
        self.assertEqual(len(refreshed["keys"]), 1)

    def test_quiet_db_window_advances_past_field_window_max_age(self):
        deck_server.FIELD_CACHE_TTL = 0.02
        deck_server.FIELD_WINDOW_MAX_AGE = 0.08

        p1, etag1 = deck_server.get_field_snapshot()
        t1_initial = json.loads(p1.decode("utf-8"))["t1"]

        # Past TTL but before FIELD_WINDOW_MAX_AGE on a quiet DB -> no rebuild
        time.sleep(0.03)
        p_mid, etag_mid = deck_server.get_field_snapshot()
        self.assertEqual((p_mid, etag_mid), (p1, etag1))

        # Past FIELD_WINDOW_MAX_AGE on a quiet DB -> bypasses fingerprint short-circuit
        time.sleep(0.07)
        p_stale, etag_stale = deck_server.get_field_snapshot()
        self.assertEqual((p_stale, etag_stale), (p1, etag1))

        deadline = time.monotonic() + 1.0
        p2, etag2 = p1, etag1
        while time.monotonic() < deadline:
            p2, etag2 = deck_server.get_field_snapshot()
            if p2 != p1:
                break
            time.sleep(0.005)

        self.assertNotEqual(p2, p1)
        self.assertEqual(etag2, etag1)
        t1_refreshed = json.loads(p2.decode("utf-8"))["t1"]
        self.assertGreater(t1_refreshed, t1_initial)

        # Backward wall-clock jump (e.g. NTP adjustment) also triggers window refresh
        deck_server.FIELD_WINDOW_MAX_AGE = 60.0
        with deck_server._FIELD_CACHE_LOCK:
            deck_server._FIELD_CACHE["built_at"] = time.monotonic() - 1.0
            deck_server._FIELD_CACHE["window_built_at"] = time.time() + 120.0

        p_jump_stale, etag_jump_stale = deck_server.get_field_snapshot()
        self.assertEqual((p_jump_stale, etag_jump_stale), (p2, etag2))

        deadline = time.monotonic() + 1.0
        p3, etag3 = p2, etag2
        while time.monotonic() < deadline:
            p3, etag3 = deck_server.get_field_snapshot()
            if p3 != p2:
                break
            time.sleep(0.005)

        self.assertNotEqual(p3, p2)
        self.assertEqual(etag3, etag2)

    def test_http_kiosk_poll_cycle_refreshes_synchronously_at_t61_and_t122(self):
        deck_server.FIELD_CACHE_TTL = 15.0
        deck_server.FIELD_WINDOW_MAX_AGE = 60.0

        server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request_field(headers=None):
            req_headers = {"X-Deck-Token": self.token}
            if headers:
                req_headers.update(headers)
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/field", headers=req_headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, resp.read(), dict(resp.headers.items())
            except urllib.error.HTTPError as err:
                body = err.read()
                hdrs = dict(err.headers.items())
                err.close()
                return err.code, body, hdrs

        try:
            # T=0s: initial kiosk poll returns HTTP 200 with ETag and t1
            status0, body0, hdrs0 = request_field()
            self.assertEqual(status0, 200)
            etag0 = hdrs0.get("ETag")
            t1_0 = json.loads(body0.decode("utf-8"))["t1"]

            # Within TTL (T+5s): matching ETag returns HTTP 304 without rebuilding
            status_ttl, body_ttl, hdrs_ttl = request_field({"If-None-Match": etag0})
            self.assertEqual(status_ttl, 304)
            self.assertEqual(body_ttl, b"")
            self.assertEqual(hdrs_ttl.get("ETag"), etag0)

            # Past TTL (T+20s) but before FIELD_WINDOW_MAX_AGE on quiet DB: extends built_at and returns 304
            with deck_server._FIELD_CACHE_LOCK:
                deck_server._FIELD_CACHE["built_at"] -= 20.0
                deck_server._FIELD_CACHE["origin_mono"] -= 20.0
                deck_server._FIELD_CACHE["window_built_at"] -= 20.0
                old_built_at = deck_server._FIELD_CACHE["built_at"]
            status_mid, body_mid, hdrs_mid = request_field({"If-None-Match": etag0})
            self.assertEqual(status_mid, 304)
            self.assertEqual(body_mid, b"")
            self.assertEqual(hdrs_mid.get("ETag"), etag0)
            with deck_server._FIELD_CACHE_LOCK:
                self.assertGreater(deck_server._FIELD_CACHE["built_at"], old_built_at)

            # T+61s: window expired, kiosk sends prior ETag -> synchronous refresh updates cached t1,
            # and because volatile t0/t1 are excluded from ETag, unchanged RF data returns 304 with stable ETag
            time.sleep(0.01)
            with deck_server._FIELD_CACHE_LOCK:
                deck_server._FIELD_CACHE["built_at"] -= 61.0
                deck_server._FIELD_CACHE["origin_mono"] -= 61.0
                deck_server._FIELD_CACHE["window_built_at"] -= 61.0
            status1, body1, hdrs1 = request_field({"If-None-Match": etag0})
            self.assertEqual(status1, 304)
            self.assertEqual(body1, b"")
            self.assertEqual(hdrs1.get("Cache-Control"), "private, no-cache")
            etag1 = hdrs1.get("ETag")
            self.assertEqual(etag1, etag0)
            with deck_server._FIELD_CACHE_LOCK:
                t1_1 = json.loads(deck_server._FIELD_CACHE["payload_bytes"].decode("utf-8"))["t1"]
            self.assertGreater(t1_1, t1_0)

            # T+122s: next expired cycle with weak ETag form -> synchronous refresh -> 304 with stable ETag
            time.sleep(0.01)
            with deck_server._FIELD_CACHE_LOCK:
                deck_server._FIELD_CACHE["built_at"] -= 61.0
                deck_server._FIELD_CACHE["origin_mono"] -= 61.0
                deck_server._FIELD_CACHE["window_built_at"] -= 61.0
            status2, body2, hdrs2 = request_field({"If-None-Match": f"W/{etag1}"})
            self.assertEqual(status2, 304)
            self.assertEqual(body2, b"")
            self.assertEqual(hdrs2.get("Cache-Control"), "private, no-cache")
            etag2 = hdrs2.get("ETag")
            self.assertEqual(etag2, etag1)
            with deck_server._FIELD_CACHE_LOCK:
                t1_2 = json.loads(deck_server._FIELD_CACHE["payload_bytes"].decode("utf-8"))["t1"]
            self.assertGreater(t1_2, t1_1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_dirty_db_matching_etag_refreshes_synchronously_while_non_matching_stays_swr(self):
        deck_server.FIELD_CACHE_TTL = 0.02
        build_count = 0
        build_lock = threading.Lock()
        bg_started = threading.Event()
        bg_release = threading.Event()

        def tracked_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
                n = build_count
            if n == 2:
                bg_started.set()
                bg_release.wait(timeout=2.0)
            return {"t0": 0, "t1": 86400 + n, "mins": 1440, "keys": [], "evts": [], "watch": [f"v{n}"]}

        deck_server.field_bundle = tracked_bundle

        # Cold build -> v1
        p1, etag1 = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p1.decode("utf-8"))["watch"], ["v1"])

        # Dirty DB and expire TTL
        time.sleep(0.03)
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:10", time.time()))
        conn.commit()
        conn.close()

        # Non-matching If-None-Match returns stale snapshot immediately (<20ms) and refreshes in background
        t0 = time.perf_counter()
        p_swr, etag_swr = deck_server.get_field_snapshot(if_none_match='"other-etag"')
        lat_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(lat_ms, 20.0, f"Non-matching ETag blocked {lat_ms:.2f}ms on warm stale cache")
        self.assertEqual((p_swr, etag_swr), (p1, etag1))
        self.assertTrue(bg_started.wait(timeout=1.0))

        # A matching-ETag caller arriving during that in-flight background refresh joins the same build
        joined = [None]
        errors = []

        def joiner():
            try:
                joined[0] = deck_server.get_field_snapshot(if_none_match=etag1)
            except Exception as exc:
                errors.append(exc)

        th = threading.Thread(target=joiner)
        th.start()
        time.sleep(0.02)
        bg_release.set()
        th.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertIsNotNone(joined[0])
        self.assertEqual(json.loads(joined[0][0].decode("utf-8"))["watch"], ["v2"])
        self.assertNotEqual(joined[0][1], etag1)
        self.assertEqual(build_count, 2)

    def test_single_flight_dedup_on_five_concurrent_expired_etag_revalidations(self):
        deck_server.FIELD_CACHE_TTL = 0.01
        deck_server.FIELD_WINDOW_MAX_AGE = 0.02
        build_count = 0
        build_lock = threading.Lock()
        lock_held = []
        entered = threading.Event()
        release = threading.Event()

        def slow_bundle():
            nonlocal build_count
            with build_lock:
                build_count += 1
                n = build_count
            acquired = deck_server._FIELD_CACHE_LOCK.acquire(blocking=False)
            lock_held.append(not acquired)
            if acquired:
                deck_server._FIELD_CACHE_LOCK.release()
            if n == 2:
                entered.set()
                release.wait(timeout=2.0)
            return {"t0": 0, "t1": 86400 + n, "mins": 1440, "keys": [], "evts": [], "watch": [f"seq:{n}"]}

        deck_server.field_bundle = slow_bundle

        # Warm cache (build 1)
        p1, etag1 = deck_server.get_field_snapshot()
        self.assertEqual(build_count, 1)

        # Expire window
        time.sleep(0.03)

        barrier = threading.Barrier(5)
        results = [None] * 5
        errors = []

        def worker(idx):
            try:
                barrier.wait(timeout=2.0)
                results[idx] = deck_server.get_field_snapshot(if_none_match=etag1)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
        for th in threads:
            th.start()
        self.assertTrue(entered.wait(timeout=2.0))
        time.sleep(0.02)
        release.set()
        for th in threads:
            th.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertEqual(build_count, 2)
        self.assertEqual(lock_held, [False, False])
        for res in results:
            self.assertEqual(res, results[0])
            self.assertNotEqual(res[1], etag1)
            self.assertEqual(json.loads(res[0].decode("utf-8"))["watch"], ["seq:2"])

    def test_expired_sync_refresh_lock_error_retains_warm_snapshot_and_recovers(self):
        deck_server.FIELD_CACHE_TTL = 15.0
        deck_server.FIELD_WINDOW_MAX_AGE = 60.0

        warm_payload, warm_etag = deck_server.get_field_snapshot()
        warm_parsed = json.loads(warm_payload.decode("utf-8"))
        self.assertEqual(len(warm_parsed["keys"]), 1)

        # Simulate expired 60s window
        time.sleep(0.01)
        with deck_server._FIELD_CACHE_LOCK:
            deck_server._FIELD_CACHE["built_at"] -= 61.0
            deck_server._FIELD_CACHE["origin_mono"] -= 61.0
            deck_server._FIELD_CACHE["window_built_at"] -= 61.0

        with mock.patch.object(
            deck_server,
            "s2_db",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            with self.assertLogs("deck_server", level="ERROR"):
                fallback_payload, fallback_etag = deck_server.get_field_snapshot(if_none_match=warm_etag)

        # Falls back to last good warm snapshot without poisoning cache
        self.assertEqual((fallback_payload, fallback_etag), (warm_payload, warm_etag))
        with deck_server._FIELD_CACHE_LOCK:
            self.assertEqual(deck_server._FIELD_CACHE["payload_bytes"], warm_payload)
            self.assertEqual(deck_server._FIELD_CACHE["etag"], warm_etag)
            self.assertEqual(deck_server._FIELD_CACHE["refreshing"], {})

        # Once lock clears, next poll with matching ETag refreshes synchronously and recovers
        time.sleep(0.01)
        fresh_payload, fresh_etag = deck_server.get_field_snapshot(if_none_match=warm_etag)
        self.assertNotEqual(fresh_payload, warm_payload)
        self.assertEqual(fresh_etag, warm_etag)
        fresh_parsed = json.loads(fresh_payload.decode("utf-8"))
        self.assertGreater(fresh_parsed["t1"], warm_parsed["t1"])
        self.assertEqual(len(fresh_parsed["keys"]), 1)

    def test_invalidate_during_sync_refresh_discards_stale_generation(self):
        deck_server.FIELD_CACHE_TTL = 0.01
        deck_server.FIELD_WINDOW_MAX_AGE = 0.02
        refresh_started = threading.Event()
        allow_finish = threading.Event()
        call_num = 0

        def controlled_bundle():
            nonlocal call_num
            call_num += 1
            n = call_num
            if n == 2:
                refresh_started.set()
                allow_finish.wait(timeout=2.0)
            return {"t0": 0, "t1": 86400 + n, "mins": 1440, "keys": [], "evts": [], "watch": [f"gen{n}"]}

        deck_server.field_bundle = controlled_bundle

        p1, etag1 = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p1.decode("utf-8"))["watch"], ["gen1"])

        time.sleep(0.03)
        sync_res = [None]

        def run_sync():
            sync_res[0] = deck_server.get_field_snapshot(if_none_match=etag1)

        th = threading.Thread(target=run_sync)
        th.start()
        self.assertTrue(refresh_started.wait(timeout=1.0))

        # Invalidate while synchronous refresh n=2 is in flight
        deck_server.invalidate_field_cache()
        allow_finish.set()
        th.join(timeout=2.0)

        # Cache must remain empty (n=2 discarded) and next call must build n=3
        with deck_server._FIELD_CACHE_LOCK:
            self.assertIsNone(deck_server._FIELD_CACHE["payload_bytes"])
        p3, _ = deck_server.get_field_snapshot()
        self.assertEqual(json.loads(p3.decode("utf-8"))["watch"], ["gen3"])


if __name__ == "__main__":
    unittest.main()
