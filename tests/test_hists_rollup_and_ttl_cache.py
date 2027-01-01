#!/usr/bin/env python3
"""Tests for 5-minute rssi_hist_5m rollup table, pruning, fallback, and background TTL cache."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _init_collector_db(db_path):
    orig_db = rf_collector.DB
    rf_collector.DB = db_path
    try:
        conn = rf_collector.db_init()
        conn.close()
    finally:
        rf_collector.DB = orig_db


class TestHistsRollupAndTTLCache(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_rollup_cache_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_collector_db(self.db_path)

        self.token = "test-hists-rollup-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db
        self._orig_hist_t = dict(rf_collector.HIST_T)
        self._orig_ttl_short = deck_server.HISTS_CACHE_TTL_SHORT
        self._orig_ttl_long = deck_server.HISTS_CACHE_TTL_LONG
        self._orig_max_entries = deck_server.HISTS_CACHE_MAX_ENTRIES

        rf_collector.HIST_T.clear()
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_hists_cache()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.s2_db = self._orig_s2_db
        deck_server.HISTS_CACHE_TTL_SHORT = self._orig_ttl_short
        deck_server.HISTS_CACHE_TTL_LONG = self._orig_ttl_long
        deck_server.HISTS_CACHE_MAX_ENTRIES = self._orig_max_entries
        deck_server.invalidate_hists_cache()
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_raw(self, path, headers=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            return resp.read()

    def test_db_init_creates_rollup_table_pk_and_indexes_idempotently(self):
        _init_collector_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            hist_indexes = {row[1] for row in conn.execute("PRAGMA index_list(rssi_hist)")}
            self.assertIn("idx_rssi_hist_key_ts", hist_indexes)
            self.assertIn("idx_rssi_hist_ts", hist_indexes)

            cols = [
                (r[1], r[2], r[5])
                for r in conn.execute("PRAGMA table_info(rssi_hist_5m)")
            ]
            self.assertEqual(
                cols,
                [
                    ("key", "TEXT", 1),
                    ("bucket", "INTEGER", 2),
                    ("v_sum", "REAL", 0),
                    ("v_cnt", "INTEGER", 0),
                ],
            )
            rollup_indexes = {row[1] for row in conn.execute("PRAGMA index_list(rssi_hist_5m)")}
            self.assertIn("idx_rssi_hist_5m_bucket", rollup_indexes)
            bkt_cols = [
                row[2] for row in conn.execute("PRAGMA index_info(idx_rssi_hist_5m_bucket)")
            ]
            self.assertEqual(bkt_cols, ["bucket"])
        finally:
            conn.close()

    def test_hist_add_rollup_upsert_math_and_bucketing(self):
        conn = sqlite3.connect(self.db_path)
        try:
            base_bucket = 1_750_000_200  # divisible by 300
            self.assertEqual(base_bucket % 300, 0)

            # 3 readings in the same 5-minute bucket (60s apart)
            self.assertTrue(rf_collector.hist_add(conn, "w:aa:bb:cc:dd:ee:01", -60, base_bucket + 10))
            # Throttled reading (< 60s) must NOT update rssi_hist or rssi_hist_5m
            self.assertFalse(rf_collector.hist_add(conn, "w:aa:bb:cc:dd:ee:01", -99, base_bucket + 30))
            self.assertTrue(rf_collector.hist_add(conn, "w:aa:bb:cc:dd:ee:01", -65, base_bucket + 70))
            self.assertTrue(rf_collector.hist_add(conn, "w:aa:bb:cc:dd:ee:01", -70, base_bucket + 130))

            # Next 5-minute bucket
            next_bucket = base_bucket + 300
            self.assertTrue(rf_collector.hist_add(conn, "w:aa:bb:cc:dd:ee:01", -52, next_bucket + 5))
            self.assertTrue(rf_collector.hist_add(conn, "w:aa:bb:cc:dd:ee:01", -53, next_bucket + 65))
            conn.commit()

            rows = conn.execute(
                "SELECT key, bucket, v_sum, v_cnt, ROUND(v_sum / v_cnt, 1) "
                "FROM rssi_hist_5m ORDER BY bucket"
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    ("w:aa:bb:cc:dd:ee:01", base_bucket, -195.0, 3, -65.0),
                    ("w:aa:bb:cc:dd:ee:01", next_bucket, -105.0, 2, -52.5),
                ],
            )
        finally:
            conn.close()

    def test_prune_db_prunes_rollup_rows_older_than_retention_s(self):
        now = 1_750_000_200.0
        cutoff = now - rf_collector.RETENTION_S
        old_bkt_1 = int(cutoff // 300) * 300 - 86400
        old_bkt_2 = int(cutoff // 300) * 300 - 300
        keep_bkt_1 = int(cutoff // 300) * 300 + 300
        keep_bkt_2 = int(now // 300) * 300

        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO rssi_hist_5m(key,bucket,v_sum,v_cnt) VALUES(?,?,?,?)",
                [
                    ("w:old1", old_bkt_1, -80.0, 1),
                    ("w:old2", old_bkt_2, -75.0, 1),
                    ("w:keep1", keep_bkt_1, -65.0, 1),
                    ("w:keep2", keep_bkt_2, -55.0, 1),
                ],
            )
            conn.commit()

            # Clock unsynced guard must skip pruning
            self.assertFalse(rf_collector.prune_db(conn, now=rf_collector.MIN_SYNCED_EPOCH_S - 1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM rssi_hist_5m").fetchone()[0], 4)

            # Synced clock prunes expired rollup buckets on 7-day RETENTION_S schedule
            self.assertTrue(rf_collector.prune_db(conn, now=now))
            remaining = [
                r[0]
                for r in conn.execute("SELECT key FROM rssi_hist_5m ORDER BY bucket").fetchall()
            ]
            self.assertEqual(remaining, ["w:keep1", "w:keep2"])
        finally:
            conn.close()

    def test_long_window_uses_rollup_table_and_short_window_uses_raw_hist(self):
        now = (int(time.time()) // 300) * 300 + 120
        now_bkt = (now // 300) * 300
        conn = sqlite3.connect(self.db_path)
        try:
            key = "w:11:22:33:44:55:01"
            # Populate both rssi_hist and rssi_hist_5m across 24h via hist_add
            # Start 24h ago so rollup covers the full window
            start_bkt = now_bkt - 287 * 300
            for b_idx in range(288):
                bkt = start_bkt + b_idx * 300
                rf_collector.HIST_T.clear()
                rf_collector.hist_add(conn, key, -70.0, float(bkt + 10))
                rf_collector.hist_add(conn, key, -60.0, float(bkt + 70))
            # Overwrite one rollup bucket's v_sum to prove mins=1440 reads from rssi_hist_5m
            conn.execute(
                "UPDATE rssi_hist_5m SET v_sum = -420.0, v_cnt = 10 WHERE key = ? AND bucket = ?",
                (key, now_bkt),
            )
            conn.commit()

            # Long window (mins=1440) serves from rssi_hist_5m (average -42.0 for newest bucket)
            res_long = deck_server.query_hists(conn, mins=1440, now=now)
            self.assertIn(key, res_long)
            self.assertEqual(len(res_long[key]), 288)
            self.assertEqual(res_long[key][-1], [now_bkt, -42.0])

            # Short window (mins=40) serves raw rssi_hist points (-70.0 and -60.0, NOT -42.0)
            res_short = deck_server.query_hists(conn, mins=40, now=now)
            self.assertIn(key, res_short)
            short_vals = [p[1] for p in res_short[key]]
            self.assertNotIn(-42.0, short_vals)
            self.assertIn(-70.0, short_vals)
            self.assertIn(-60.0, short_vals)
        finally:
            conn.close()

    def test_cold_start_and_partial_rollup_fallback_with_no_gaps(self):
        now = (int(time.time()) // 300) * 300 + 60
        now_bkt = (now // 300) * 300
        start_bkt = now_bkt - 287 * 300

        conn = sqlite3.connect(self.db_path)
        try:
            key = "w:aa:bb:cc:00:00:01"
            # Seed 24h of raw rssi_hist rows (1 per 5m bucket = 288 points)
            raw_rows = [
                (key, float(start_bkt + i * 300 + 30), float(-75 + (i % 10)))
                for i in range(288)
            ]
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)", raw_rows)

            # Case 1: Empty rssi_hist_5m -> falls back to bucketed raw rssi_hist
            conn.commit()
            res_empty = deck_server.query_hists(conn, mins=1440, now=now)
            self.assertIn(key, res_empty)
            self.assertGreaterEqual(len(res_empty[key]), 287)

            # Case 2: Partially populated rssi_hist_5m (only last 2 hours = 24 buckets)
            # Must fall back to bucketed raw rssi_hist so Time Machine has no 22-hour gap!
            partial_rows = [
                (key, now_bkt - i * 300, -50.0, 1)
                for i in range(24)
            ]
            conn.executemany(
                "INSERT INTO rssi_hist_5m(key,bucket,v_sum,v_cnt) VALUES(?,?,?,?)",
                partial_rows,
            )
            conn.commit()

            traced = []
            conn.set_trace_callback(traced.append)
            try:
                res_partial = deck_server.query_hists(conn, mins=1440, now=now)
            finally:
                conn.set_trace_callback(None)

            self.assertEqual(len(traced), 1)
            self.assertIn(key, res_partial)
            self.assertGreaterEqual(
                len(res_partial[key]),
                287,
                f"Expected full 24h fallback without gaps, got {len(res_partial[key])} points",
            )
            # Verify earliest timestamp spans the full 24h window (not truncated to 2h)
            self.assertLessEqual(res_partial[key][0][0], start_bkt + 300)
        finally:
            conn.close()

        # Case 3: Legacy read-only DB without rssi_hist_5m table at all
        legacy_path = os.path.join(self.tmpdir, "legacy_no_rollup.db")
        lconn = sqlite3.connect(legacy_path)
        try:
            lconn.executescript(
                """
                CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
                CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
                CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
                """
            )
            lconn.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                [("w:legacy:01", float(now - i * 600), -68.0) for i in range(20)],
            )
            lconn.commit()
        finally:
            lconn.close()

        ro = sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True)
        try:
            res_legacy = deck_server.query_hists(ro, mins=1440, now=now)
            self.assertIn("w:legacy:01", res_legacy)
            self.assertEqual(len(res_legacy["w:legacy:01"]), 20)
        finally:
            ro.close()

    def test_rollup_24h_payload_bounded_under_400kib_and_17280_points(self):
        now = (int(time.time()) // 300) * 300 + 60
        now_bkt = (now // 300) * 300
        start_bkt = now_bkt - 287 * 300

        conn = sqlite3.connect(self.db_path)
        try:
            # 60 keys x 288 5-minute buckets = 17,280 rollup rows
            rollup_rows = [
                (
                    f"w:aa:bb:cc:dd:{k:02x}",
                    start_bkt + b * 300,
                    float((-75 + ((k + b) % 25)) * 5),
                    5,
                )
                for k in range(60)
                for b in range(288)
            ]
            conn.executemany(
                "INSERT INTO rssi_hist_5m(key,bucket,v_sum,v_cnt) VALUES(?,?,?,?)",
                rollup_rows,
            )
            conn.commit()
        finally:
            conn.close()

        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db

        # Cold miss -> 1 SQLite query
        raw = self._get_raw("/api/hists?mins=1440")
        self.assertEqual(len(traced), 1)
        self.assertLess(len(raw), 400 * 1024, f"24h rollup payload too large: {len(raw)} bytes")
        text = raw.decode("utf-8")
        self.assertNotIn(": ", text)
        self.assertNotIn(", ", text)

        data = json.loads(text)
        self.assertEqual(len(data), 60)
        total_pts = sum(len(pts) for pts in data.values())
        self.assertLessEqual(total_pts, 17280)
        self.assertEqual(total_pts, 60 * 288)
        for k, pts in data.items():
            self.assertEqual(len(pts), 288)
            tss = [p[0] for p in pts]
            self.assertEqual(tss, sorted(tss))
            gaps = {tss[i + 1] - tss[i] for i in range(len(tss) - 1)}
            self.assertEqual(gaps, {300})

        # Warm cache hit -> 0 SQLite queries and < 5 ms
        traced.clear()
        t0 = time.perf_counter()
        raw_hit = self._get_raw("/api/hists?mins=1440")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(traced), 0)
        self.assertEqual(raw_hit, raw)
        # In-process snapshot lookup itself is sub-millisecond
        t_snap0 = time.perf_counter()
        snap_bytes, _ = deck_server.get_hists_snapshot(mins=1440)
        snap_ms = (time.perf_counter() - t_snap0) * 1000.0
        self.assertEqual(snap_bytes, raw)
        self.assertLess(snap_ms, 5.0, f"Cache hit took {snap_ms:.2f}ms (HTTP {elapsed_ms:.2f}ms)")

    def test_cache_hit_zero_queries_and_sub_5ms_for_both_40m_and_1440m(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            rf_collector.hist_add(conn, "w:00:11:22:33:44:55", -62.0, now - 60)
            conn.commit()
        finally:
            conn.close()

        opens = {"n": 0}

        def counting_s2_db():
            opens["n"] += 1
            return self._orig_s2_db()

        deck_server.s2_db = counting_s2_db

        for mins in (40, 1440):
            # Cold miss
            before = opens["n"]
            b1, et1 = deck_server.get_hists_snapshot(mins=mins)
            self.assertEqual(opens["n"], before + 1)

            # Warm cache hit: 0 SQLite opens, < 5ms
            t0 = time.perf_counter()
            b2, et2 = deck_server.get_hists_snapshot(mins=mins)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(opens["n"], before + 1)
            self.assertEqual((b2, et2), (b1, et1))
            self.assertLess(elapsed_ms, 5.0)

    def test_cold_miss_and_stale_ttl_background_refresh_single_flight_coalescing(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            rf_collector.hist_add(conn, "w:aa:00:00:00:00:01", -60.0, now - 60)
            conn.commit()
        finally:
            conn.close()

        deck_server.HISTS_CACHE_TTL_SHORT = 0.05

        # 1. Cold-miss single-flight coalescing across 6 concurrent callers
        entered = threading.Event()
        release = threading.Event()
        build_calls = {"n": 0}
        orig_query_hists = deck_server.query_hists

        def slow_query_hists(*args, **kwargs):
            build_calls["n"] += 1
            entered.set()
            release.wait(timeout=5.0)
            return orig_query_hists(*args, **kwargs)

        with mock.patch.object(deck_server, "query_hists", side_effect=slow_query_hists):
            results = []
            errors = []

            def worker():
                try:
                    results.append(deck_server.get_hists_snapshot(mins=40))
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            self.assertTrue(entered.wait(timeout=5.0))
            time.sleep(0.03)
            release.set()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 6)
        self.assertEqual(build_calls["n"], 1)
        first_payload = json.loads(results[0][0].decode("utf-8"))
        self.assertIn("w:aa:00:00:00:00:01", first_payload)

        # 2. Write a new reading to rf.db and wait past TTL -> stale-while-revalidate
        #    coalesces 6 concurrent polls into ONE background refresh while returning immediately
        conn = sqlite3.connect(self.db_path)
        try:
            rf_collector.HIST_T.clear()
            rf_collector.hist_add(conn, "w:aa:00:00:00:00:02", -55.0, time.time())
            conn.commit()
        finally:
            conn.close()

        time.sleep(0.08)

        bg_entered = threading.Event()
        bg_release = threading.Event()
        bg_done = threading.Event()
        bg_calls = {"n": 0}

        def slow_bg_query(*args, **kwargs):
            bg_calls["n"] += 1
            bg_entered.set()
            bg_release.wait(timeout=5.0)
            try:
                return orig_query_hists(*args, **kwargs)
            finally:
                bg_done.set()

        with mock.patch.object(deck_server, "query_hists", side_effect=slow_bg_query):
            swr_results = []
            t_start = time.perf_counter()

            def swr_worker():
                swr_results.append(deck_server.get_hists_snapshot(mins=40))

            swr_threads = [threading.Thread(target=swr_worker) for _ in range(6)]
            for t in swr_threads:
                t.start()
            for t in swr_threads:
                t.join(timeout=5.0)
            swr_elapsed_ms = (time.perf_counter() - t_start) * 1000.0

            # All 6 callers got stale payload immediately without blocking on bg_release!
            self.assertEqual(len(swr_results), 6)
            for payload_bytes, _ in swr_results:
                self.assertEqual(payload_bytes, results[0][0])
            self.assertLess(swr_elapsed_ms, 200.0)

            self.assertTrue(bg_entered.wait(timeout=5.0))
            bg_release.set()
            self.assertTrue(bg_done.wait(timeout=5.0))

        # Wait briefly for background thread to commit cache entry
        deadline = time.monotonic() + 2.0
        updated_payload = None
        while time.monotonic() < deadline:
            b_now, _ = deck_server.get_hists_snapshot(mins=40)
            parsed = json.loads(b_now.decode("utf-8"))
            if "w:aa:00:00:00:00:02" in parsed:
                updated_payload = parsed
                break
            time.sleep(0.01)

        self.assertEqual(bg_calls["n"], 1, "Concurrent stale polls must coalesce into 1 bg refresh")
        self.assertIsNotNone(updated_payload)
        self.assertIn("w:aa:00:00:00:00:02", updated_payload)

    def test_hists_cache_lru_bounds_entries_in_memory(self):
        deck_server.HISTS_CACHE_MAX_ENTRIES = 3
        for mins in (40, 60, 120, 240, 1440):
            deck_server.get_hists_snapshot(mins=mins)
        with deck_server._HISTS_CACHE_LOCK:
            self.assertEqual(len(deck_server._HISTS_CACHE["entries"]), 3)
            keys = [k[1] for k in deck_server._HISTS_CACHE["entries"].keys()]
        self.assertEqual(keys, [120, 240, 1440])


if __name__ == "__main__":
    unittest.main()
