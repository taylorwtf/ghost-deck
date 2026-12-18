#!/usr/bin/env python3
"""Tests for rssi_hist indexing, batched /api/hists downsampling, and /api/graph projection."""

import json
import os
import shutil
import sqlite3
import statistics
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
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _create_unindexed_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER,
            rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL
        );
        CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS notes(key TEXT, txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
        """
    )
    conn.commit()
    conn.close()


def _index_names(db_path):
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='rssi_hist'"
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


class TestSelfHealingIndexes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_idx_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_collector_db = rf_collector.DB
        self._orig_server_db = deck_server.RFDB

    def tearDown(self):
        rf_collector.DB = self._orig_collector_db
        deck_server.RFDB = self._orig_server_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_rf_collector_db_init_self_heals_unindexed_db(self):
        _create_unindexed_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:aa:bb:cc:dd:ee:01", now, -62.0))
        conn.commit()
        conn.close()

        self.assertEqual(_index_names(self.db_path), set())

        rf_collector.DB = self.db_path
        c = rf_collector.db_init()
        c.close()

        idxs = _index_names(self.db_path)
        self.assertIn("idx_rssi_hist_key_ts", idxs)
        self.assertIn("idx_rssi_hist_ts", idxs)

        conn = sqlite3.connect(self.db_path)
        count = conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)

    def test_deck_server_ensure_rfdb_indexes_self_heals_unindexed_db(self):
        _create_unindexed_db(self.db_path)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO rssi_hist VALUES(?, ?, ?)", ("w:aa:bb:cc:dd:ee:02", now, -70.0))
        conn.commit()
        conn.close()

        deck_server.RFDB = self.db_path
        self.assertTrue(deck_server.ensure_rfdb_indexes())

        idxs = _index_names(self.db_path)
        self.assertIn("idx_rssi_hist_key_ts", idxs)
        self.assertIn("idx_rssi_hist_ts", idxs)

        conn = sqlite3.connect(self.db_path)
        count = conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)

    def test_deck_server_ensure_rfdb_indexes_handles_missing_and_locked_db(self):
        deck_server.RFDB = os.path.join(self.tmpdir, "does_not_exist.db")
        self.assertFalse(deck_server.ensure_rfdb_indexes())

        _create_unindexed_db(self.db_path)
        deck_server.RFDB = self.db_path
        orig_wr_db = deck_server.wr_db
        try:
            def _locked_wr_db():
                raise sqlite3.OperationalError("database is locked")

            deck_server.wr_db = _locked_wr_db
            self.assertFalse(deck_server.ensure_rfdb_indexes())
        finally:
            deck_server.wr_db = orig_wr_db


class TestHistsAndGraphAPI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_hg_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _create_unindexed_db(self.db_path)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-hists-graph-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.ensure_rfdb_indexes()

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
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, authed=True):
        headers = {}
        if authed:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_explain_query_plan_uses_indexes_with_zero_full_table_scans(self):
        conn = sqlite3.connect(self.db_path)
        now = time.time()
        rows = [
            (f"w:aa:bb:cc:dd:ee:{k:02x}", now - i * 60, -60.0)
            for k in range(10)
            for i in range(60)
        ]
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows)
        conn.commit()

        t0 = now - 3600
        raw_sql = (
            "WITH top_keys AS ("
            " SELECT key FROM rssi_hist WHERE ts>=?"
            " GROUP BY key ORDER BY MAX(ts) DESC LIMIT 60"
            ") "
            "SELECT r.key, r.ts, r.v "
            "FROM top_keys tk "
            "JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ? "
            "ORDER BY r.key, r.ts"
        )
        bucket_sql = (
            "WITH top_keys AS ("
            " SELECT key FROM rssi_hist WHERE ts>=?"
            " GROUP BY key ORDER BY MAX(ts) DESC LIMIT 60"
            ") "
            "SELECT r.key, CAST(r.ts / ? AS INTEGER) * ? AS bts, ROUND(AVG(r.v), 1) "
            "FROM top_keys tk "
            "JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ? "
            "GROUP BY r.key, CAST(r.ts / ? AS INTEGER) "
            "ORDER BY r.key, bts"
        )

        for label, sql, params in [
            ("raw", raw_sql, (t0, t0)),
            ("bucket", bucket_sql, (t0, 60, 60, t0, 60)),
        ]:
            plan_lines = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]
            self.assertTrue(
                any("idx_rssi_hist_key_ts" in ln for ln in plan_lines),
                f"{label} plan missing idx_rssi_hist_key_ts: {plan_lines}",
            )
            for ln in plan_lines:
                if "rssi_hist" in ln:
                    self.assertTrue(
                        "INDEX" in ln,
                        f"{label} plan had full table scan on rssi_hist: {plan_lines}",
                    )
        conn.close()

    def test_hists_legacy_and_bucket_downsampling(self):
        now = int(time.time() // 60) * 60
        conn = sqlite3.connect(self.db_path)
        k1 = "w:11:22:33:44:55:01"
        k2 = "w:11:22:33:44:55:02"
        # Insert 4 samples inside the same 60-second bucket for k1, and 2 samples in another bucket
        b0 = now - 600
        b1 = now - 540
        rows = [
            (k1, b0 + 1, -60.0),
            (k1, b0 + 15, -64.0),
            (k1, b0 + 30, -62.0),
            (k1, b0 + 45, -66.0),
            (k1, b1 + 5, -50.0),
            (k1, b1 + 25, -54.0),
            (k2, b0 + 10, -75.0),
        ]
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows)
        conn.commit()
        conn.close()

        # Legacy call without bucket_s
        code, body = self._get("/api/hists?mins=40")
        self.assertEqual(code, 200)
        legacy = json.loads(body)
        self.assertEqual(set(legacy.keys()), {k1, k2})
        self.assertEqual(len(legacy[k1]), 6)
        self.assertEqual(legacy[k1][0], [round(b0 + 1), -60.0])
        self.assertEqual(legacy[k2], [[round(b0 + 10), -75.0]])

        # Explicit bucket_s=0 matches legacy output
        code0, body0 = self._get("/api/hists?mins=40&bucket_s=0")
        self.assertEqual(code0, 200)
        self.assertEqual(json.loads(body0), legacy)

        # Downsampled with bucket_s=60 -> at most 1 point per key per 60s bucket
        code_b, body_b = self._get("/api/hists?mins=40&bucket_s=60")
        self.assertEqual(code_b, 200)
        ds = json.loads(body_b)
        self.assertEqual(set(ds.keys()), {k1, k2})
        self.assertEqual(len(ds[k1]), 2)
        buckets_k1 = [p[0] for p in ds[k1]]
        self.assertEqual(len(buckets_k1), len(set(buckets_k1)))
        self.assertEqual(ds[k1][0][1], -63.0)  # avg(-60,-64,-62,-66)
        self.assertEqual(ds[k1][1][1], -52.0)  # avg(-50,-54)

    def test_graph_api_computes_nodes_edges_degrees_and_empty_case(self):
        # Empty DB returns valid empty graph
        code, body = self._get("/api/graph?mins=1440")
        self.assertEqual(code, 200)
        empty = json.loads(body)
        self.assertEqual(empty["nodes"], [])
        self.assertEqual(empty["edges"], [])

        # Unauthenticated request rejected
        code_unauth, _ = self._get("/api/graph?mins=1440", authed=False)
        self.assertEqual(code_unauth, 401)

        # Seed co-present mobile contacts and same-SSID anchor contacts
        now = int(time.time() // 300) * 300
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("aa:bb:cc:00:00:01", "MESH_CORP", 6, 2437, -55, "WPA2", "Cisco", now - 72000, now),
                ("aa:bb:cc:00:00:02", "MESH_CORP", 36, 5180, -58, "WPA2", "Cisco", now - 72000, now),
                ("aa:bb:cc:00:00:03", "MOBILE_A", 1, 2412, -64, "WPA2", "Apple", now - 3600, now),
                ("aa:bb:cc:00:00:04", "MOBILE_B", 1, 2412, -66, "WPA2", "Apple", now - 3600, now),
            ],
        )
        rows = []
        # Two anchor APs sharing SSID across 60 buckets (5 hours)
        for b in range(60):
            ts = now - b * 300
            rows.append(("w:aa:bb:cc:00:00:01", ts, -55.0))
            rows.append(("w:aa:bb:cc:00:00:02", ts, -58.0))
        # Two mobile devices co-present in the same 8 buckets (lift > 1.4, bcnt < 0.5*NB)
        for b in range(8):
            ts = now - b * 300
            rows.append(("w:aa:bb:cc:00:00:03", ts, -64.0))
            rows.append(("w:aa:bb:cc:00:00:04", ts, -66.0))
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows)
        conn.commit()
        conn.close()

        code, body = self._get("/api/graph?mins=1440")
        self.assertEqual(code, 200)
        g = json.loads(body)
        self.assertEqual(len(g["nodes"]), 4)
        self.assertGreaterEqual(len(g["edges"]), 2)

        by_key = {n["k"]: n for n in g["nodes"]}
        self.assertGreaterEqual(by_key["w:aa:bb:cc:00:00:01"]["deg"], 1)
        self.assertGreaterEqual(by_key["w:aa:bb:cc:00:00:02"]["deg"], 1)
        self.assertGreaterEqual(by_key["w:aa:bb:cc:00:00:03"]["deg"], 1)
        self.assertGreaterEqual(by_key["w:aa:bb:cc:00:00:04"]["deg"], 1)
        self.assertTrue(by_key["w:aa:bb:cc:00:00:03"]["mobile"])
        self.assertFalse(by_key["w:aa:bb:cc:00:00:01"]["mobile"])

    def test_benchmark_86400_rows_24h_latency_and_payload(self):
        now = int(time.time() // 60) * 60
        conn = sqlite3.connect(self.db_path)
        # 60 keys * 1440 samples over 24h = 86,400 rows (1 sample every 15s across 6h, or 1/min across 24h;
        # use 15s spacing for 6h and 30s spacing so 60s buckets compress multiple samples per bucket)
        rows = []
        for k in range(60):
            key = f"w:de:ad:be:ef:{k:02x}:01"
            for i in range(1440):
                # 1440 samples spread over 12h (30s interval) -> 2 samples per 60s bucket
                rows.append((key, now - i * 30, -50.0 - (k % 35)))
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows)
        conn.commit()
        conn.close()

        raw_times = []
        raw_bytes = 0
        for _ in range(5):
            t0 = time.perf_counter()
            code, body = self._get("/api/hists?mins=1440")
            raw_times.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(code, 200)
            raw_bytes = len(body)

        ds_times = []
        ds_bytes = 0
        for _ in range(5):
            t0 = time.perf_counter()
            code, body = self._get("/api/hists?mins=1440&bucket_s=60")
            ds_times.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(code, 200)
            ds_bytes = len(body)

        graph_times = []
        graph_bytes = 0
        for _ in range(5):
            t0 = time.perf_counter()
            code, body = self._get("/api/graph?mins=1440")
            graph_times.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(code, 200)
            graph_bytes = len(body)

        raw_med = statistics.median(raw_times)
        ds_med = statistics.median(ds_times)
        graph_med = statistics.median(graph_times)

        self.assertLess(raw_med, 694.26, f"raw median {raw_med:.2f}ms not below 694.26ms baseline")
        self.assertLess(ds_med, 694.26, f"downsampled median {ds_med:.2f}ms not below 694.26ms baseline")
        self.assertLess(graph_med, 694.26, f"graph median {graph_med:.2f}ms not below 694.26ms baseline")
        self.assertLess(ds_bytes, raw_bytes)
        self.assertLess(ds_bytes, 1_815_900)
        self.assertLess(graph_bytes, 100_000)


if __name__ == "__main__":
    unittest.main()
