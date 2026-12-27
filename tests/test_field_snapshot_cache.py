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
            # First GET returns 200 OK + quoted SHA-256 ETag
            status1, body1, hdrs1 = request_field()
            self.assertEqual(status1, 200)
            etag1 = hdrs1.get("ETag")
            self.assertIsNotNone(etag1)
            expected_etag = f'"{hashlib.sha256(body1).hexdigest()}"'
            self.assertEqual(etag1, expected_etag)
            parsed1 = json.loads(body1.decode("utf-8"))
            self.assertEqual(len(parsed1["keys"]), 1)
            self.assertEqual(parsed1["keys"][0]["k"], "w:aa:bb:cc:dd:ee:10")

            # Conditional GET with matching ETag returns 304 Not Modified + ETag + empty body
            status2, body2, hdrs2 = request_field({"If-None-Match": etag1})
            self.assertEqual(status2, 304)
            self.assertEqual(body2, b"")
            self.assertEqual(hdrs2.get("ETag"), etag1)

            # Weak ETag form also matches
            status3, body3, hdrs3 = request_field({"If-None-Match": f"W/{etag1}"})
            self.assertEqual(status3, 304)
            self.assertEqual(body3, b"")
            self.assertEqual(hdrs3.get("ETag"), etag1)

            # Non-matching ETag returns 200 OK with cached body
            status4, body4, hdrs4 = request_field({"If-None-Match": '"deadbeef"'})
            self.assertEqual(status4, 200)
            self.assertEqual(body4, body1)
            self.assertEqual(hdrs4.get("ETag"), etag1)

            # Mutating watchlist invalidates cache -> old ETag returns 200 OK with updated watch + new ETag
            deck_server.do_action(
                {"action": "watch_add", "key": "w:aa:bb:cc:dd:ee:10"},
                auth_token=self.token,
            )
            status5, body5, hdrs5 = request_field({"If-None-Match": etag1})
            self.assertEqual(status5, 200)
            etag5 = hdrs5.get("ETag")
            self.assertNotEqual(etag5, etag1)
            self.assertEqual(etag5, f'"{hashlib.sha256(body5).hexdigest()}"')
            self.assertEqual(json.loads(body5.decode("utf-8"))["watch"], ["w:aa:bb:cc:dd:ee:10"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
