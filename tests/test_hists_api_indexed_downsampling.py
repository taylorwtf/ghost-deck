#!/usr/bin/env python3
"""Tests for single indexed /api/hists query, bucketed downsampling, and idx_rssi_hist_key_ts."""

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

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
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


class TestHistsApiIndexedDownsampling(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_hists_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_collector_db(self.db_path)

        self.token = "test-hists-indexed-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_raw(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            return resp.read()

    def test_db_init_creates_composite_key_ts_index_idempotently(self):
        # Call db_init a second time to verify CREATE INDEX IF NOT EXISTS idempotency
        _init_collector_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            indexes = {row[1]: row for row in conn.execute("PRAGMA index_list(rssi_hist)")}
            self.assertIn("idx_rssi_hist_ts", indexes)
            self.assertIn("idx_rssi_hist_key_ts", indexes)
            cols = [row[2] for row in conn.execute("PRAGMA index_info(idx_rssi_hist_key_ts)")]
            self.assertEqual(cols, ["key", "ts"])
        finally:
            conn.close()

    def test_explain_query_plan_uses_index_search_for_hists_and_contact(self):
        conn = sqlite3.connect(self.db_path)
        try:
            now = time.time()
            # Seed rows so SQLite planner has realistic structure
            rows = [
                (f"w:aa:bb:cc:00:{k:02x}", now - i * 60.0, -65.0)
                for i in range(100)
                for k in range(10)
            ]
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()

            for mins in (40, 360, 1440):
                sql, params = deck_server._hists_query_spec(mins, now - mins * 60)
                plan_lines = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
                plan_text = "\n".join(plan_lines)
                self.assertIn(
                    "SEARCH",
                    plan_text,
                    f"Expected index SEARCH in EXPLAIN QUERY PLAN for mins={mins}:\n{plan_text}",
                )
                self.assertNotIn(
                    "SCAN rssi_hist",
                    plan_text,
                    f"Unexpected full scan of rssi_hist for mins={mins}:\n{plan_text}",
                )

            # Verify contact_api lookups on rssi_hist use idx_rssi_hist_key_ts
            contact_plan_1 = "\n".join(
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts,v FROM rssi_hist WHERE key=? ORDER BY ts DESC LIMIT 720",
                    ("w:aa:bb:cc:00:01",),
                )
            )
            self.assertIn("idx_rssi_hist_key_ts", contact_plan_1)

            contact_plan_2 = "\n".join(
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts,v FROM rssi_hist WHERE key=? AND ts>?",
                    ("w:aa:bb:cc:00:01", now - 7 * 86400),
                )
            )
            self.assertIn("idx_rssi_hist_key_ts", contact_plan_2)
        finally:
            conn.close()

    def test_hists_api_executes_exactly_one_query_per_request(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            for k in range(20):
                key = f"w:10:20:30:40:00:{k:02x}"
                for i in range(60):
                    rows.append((key, now - i * 60.0, float(-70 + (k % 10))))
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db

        for path in ("/api/hists", "/api/hists?mins=40", "/api/hists?mins=360", "/api/hists?mins=1440"):
            traced.clear()
            raw = self._get_raw(path)
            self.assertEqual(
                len(traced),
                1,
                f"Expected exactly 1 SQLite query for {path}, got {len(traced)}: {traced}",
            )
            # Compact JSON: no ": " or ", " separators
            text = raw.decode("utf-8")
            self.assertNotIn(": ", text)
            self.assertNotIn(", ", text)
            data = json.loads(text)
            self.assertEqual(len(data), 20)

    def test_key_limit_60_active_ordering_and_full_res_at_40m(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # 75 active keys within the last 40 minutes, with distinct latest timestamps
            for k in range(75):
                key = f"w:aa:00:00:00:00:{k:02x}"
                # Insert out of order to verify chronological output ordering
                for offset in (600, 1800, 120, 1200):
                    ts = now - offset - (74 - k)  # higher k -> more recent
                    rows.append((key, float(ts), float(-80 + (offset // 60))))
            # 10 stale keys outside the 40-minute window (2 hours ago)
            for k in range(10):
                rows.append((f"w:ff:ff:ff:ff:00:{k:02x}", float(now - 7200), -90.0))
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        raw = self._get_raw("/api/hists?mins=40")
        data = json.loads(raw.decode("utf-8"))

        # Exactly top 60 most recent active keys (k = 15..74)
        self.assertEqual(len(data), 60)
        expected_keys = {f"w:aa:00:00:00:00:{k:02x}" for k in range(15, 75)}
        self.assertEqual(set(data.keys()), expected_keys)

        # Full resolution (all 4 points) and strictly chronological ordering
        for k, pts in data.items():
            self.assertEqual(len(pts), 4)
            tss = [p[0] for p in pts]
            self.assertEqual(tss, sorted(tss))
            self.assertEqual(len(set(tss)), 4)

    def test_empty_database_returns_empty_json_object(self):
        raw = self._get_raw("/api/hists?mins=1440")
        self.assertEqual(raw, b"{}")

    def test_contact_api_behavior_preserved(self):
        key = "w:11:22:33:44:55:66"
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)",
                [(key, float(now - 180), -72.0), (key, float(now - 60), -64.0)],
            )
            conn.commit()
        finally:
            conn.close()

        data = json.loads(self._get_raw(f"/api/contact?key={key}").decode("utf-8"))
        self.assertEqual(data["key"], key)
        self.assertEqual(data["hist"], [[now - 180, -72.0], [now - 60, -64.0]])
        self.assertGreaterEqual(data["active_days_7d"], 1)

    def test_172800_row_benchmark_fixture_bounds_and_bucket_spacing(self):
        """60-key x 2,880-row (172,800 rows) fixture: query count, <=288 pts/key, <=300s spacing, <400 KiB."""
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # 2,880 1-minute samples per key across 60 keys = 172,800 rows (48h)
            for i in range(2880, 0, -1):
                ts = float(now - i * 60)
                for k in range(60):
                    rows.append((f"w:aa:bb:cc:dd:{k:02x}", ts, float(-75 + ((k + i) % 25))))
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db

        # 1. Verify mins=1440
        traced.clear()
        raw_1440 = self._get_raw("/api/hists?mins=1440")
        self.assertEqual(len(traced), 1)
        self.assertLess(
            len(raw_1440),
            400 * 1024,
            f"Expected < 400 KiB payload at mins=1440, got {len(raw_1440)} bytes",
        )
        text_1440 = raw_1440.decode("utf-8")
        self.assertNotIn(": ", text_1440)
        self.assertNotIn(", ", text_1440)

        data_1440 = json.loads(text_1440)
        self.assertEqual(len(data_1440), 60)
        total_points = sum(len(pts) for pts in data_1440.values())
        self.assertLessEqual(total_points, 60 * 288)
        self.assertGreater(total_points, 60 * 280)

        for k, pts in data_1440.items():
            self.assertLessEqual(len(pts), 288, f"Key {k} exceeded 288 buckets: {len(pts)}")
            tss = [p[0] for p in pts]
            self.assertEqual(tss, sorted(tss), f"Key {k} timestamps not ascending")
            # Every consecutive bucket spacing must be <= 300s (so tmCons bd<=300 always finds a sample)
            max_gap = max(tss[i + 1] - tss[i] for i in range(len(tss) - 1))
            self.assertLessEqual(
                max_gap,
                300,
                f"Key {k} had bucket gap {max_gap}s > 300s",
            )

        # 2. Verify mins=40 returns full 1-minute resolution in 1 query
        traced.clear()
        raw_40 = self._get_raw("/api/hists?mins=40")
        self.assertEqual(len(traced), 1)
        data_40 = json.loads(raw_40.decode("utf-8"))
        self.assertEqual(len(data_40), 60)
        for k, pts in data_40.items():
            self.assertGreaterEqual(len(pts), 39)
            self.assertLessEqual(len(pts), 41)
            tss = [p[0] for p in pts]
            self.assertEqual(tss, sorted(tss))
            self.assertEqual(max(tss[i + 1] - tss[i] for i in range(len(tss) - 1)), 60)

    def test_query_hists_filters_invalid_and_non_positive_timestamps(self):
        now = 1770000000.0
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)",
                [
                    ("w:aa:00:00:00:00:01", now - 120.0, -60.0),
                    ("w:aa:00:00:00:00:01", now - 60.0, -58.0),
                    ("w:aa:00:00:00:00:01", None, -65.0),
                    ("w:aa:00:00:00:00:01", 0.0, -66.0),
                    ("w:aa:00:00:00:00:01", -15.0, -67.0),
                    ("w:aa:00:00:00:00:01", 0.2, -68.0),
                    ("w:aa:00:00:00:00:01", "not-a-timestamp", -69.0),
                    ("w:aa:00:00:00:00:02", 0.0, -70.0),
                    ("w:aa:00:00:00:00:02", None, -71.0),
                    ("w:aa:00:00:00:00:02", -5.0, -72.0),
                ],
            )
            conn.commit()

            # Check with normal `now` (catches string/NULL/bad rows in SQLite)
            res_40 = deck_server.query_hists(conn, mins=40, now=now)
            self.assertEqual(
                res_40,
                {"w:aa:00:00:00:00:01": [[int(now - 120), -60.0], [int(now - 60), -58.0]]},
            )
            res_1440 = deck_server.query_hists(conn, mins=1440, now=now)
            self.assertIn("w:aa:00:00:00:00:01", res_1440)
            self.assertNotIn("w:aa:00:00:00:00:02", res_1440)
            for pts in res_1440.values():
                for ts, _v in pts:
                    self.assertIsInstance(ts, int)
                    self.assertGreater(ts, 0)

            # Check with small `now` where t0 < 0 so ts=0, -15, 0.2 pass SQL `ts >= t0`
            res_low_t0 = deck_server.query_hists(conn, mins=40, now=100.0)
            self.assertEqual(
                res_low_t0,
                {"w:aa:00:00:00:00:01": [[int(now - 120), -60.0], [int(now - 60), -58.0]]},
            )
        finally:
            conn.close()

    def test_meta_api_returns_wifi_ssids_beyond_24_cap_and_filters_placeholders(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            # 30 valid Wi-Fi BSSIDs (6 older ones fall outside wifi_rows(n=24))
            rows = []
            for idx in range(30):
                bssid = f"aa:bb:cc:00:00:{idx:02x}"
                ssid = f"  CorpMesh_{idx % 5}  " if idx % 2 == 0 else f"CorpMesh_{idx % 5}"
                rows.append((bssid, ssid, 6, 2437, -60, "WPA2", "Vendor", now - 7200, now - (30 - idx) * 10))
            # Placeholder and blank SSIDs that must be excluded
            rows.extend([
                ("bb:00:00:00:00:01", "", 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
                ("bb:00:00:00:00:02", "   ", 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
                ("bb:00:00:00:00:03", "\t\n", 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
                ("bb:00:00:00:00:04", "?", 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
                ("bb:00:00:00:00:05", "<hidden>", 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
                ("bb:00:00:00:00:06", "  <hidden>  ", 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
                ("bb:00:00:00:00:07", None, 6, 2437, -65, "WPA2", "Vendor", now - 100, now),
            ])
            conn.executemany(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.commit()
            # Verify wifi_rows(n=24) cap is preserved
            self.assertEqual(len(deck_server.wifi_rows(n=24, conn=conn)), 24)
        finally:
            conn.close()

        meta = json.loads(self._get_raw("/api/meta").decode("utf-8"))
        self.assertIn("watch", meta)
        self.assertIn("occ", meta)
        self.assertIn("presence_1h", meta)
        self.assertIn("hist_rows", meta)
        self.assertIn("wifi_ssids", meta)
        wifi_ssids = meta["wifi_ssids"]
        self.assertEqual(len(wifi_ssids), 30)
        for idx in range(30):
            key = f"w:aa:bb:cc:00:00:{idx:02x}"
            self.assertEqual(wifi_ssids.get(key), f"CorpMesh_{idx % 5}")
        for bad_idx in range(1, 8):
            self.assertNotIn(f"w:bb:00:00:00:00:{bad_idx:02x}", wifi_ssids)

    def test_rssi_hist_keys_schema_trigger_monotonic_and_idempotent_backfill(self):
        import rfdb_fleet

        conn = sqlite3.connect(self.db_path)
        try:
            cols = [
                (r[1], r[2], r[5])
                for r in conn.execute("PRAGMA table_info(rssi_hist_keys)")
            ]
            self.assertEqual(
                cols,
                [("node_id", "TEXT", 1), ("key", "TEXT", 2), ("last_ts", "REAL", 0)],
            )
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(rssi_hist_keys)")}
            self.assertIn("idx_rssi_hist_keys_last_ts", indexes)
            self.assertIn("idx_rssi_hist_keys_node_last_ts", indexes)
            trig = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name='trg_rssi_hist_keys_ai'"
            ).fetchone()
            self.assertIsNotNone(trig)

            # Trigger updates last_ts monotonically and ignores older out-of-order samples
            now = 1_750_000_000.0
            conn.execute(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                ("w:aa:bb:cc:00:01", now - 300.0, -70.0, "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                ("w:aa:bb:cc:00:01", now - 60.0, -65.0, "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                ("w:aa:bb:cc:00:01", now - 600.0, -75.0, "tb-x704v"),
            )
            conn.commit()
            row = conn.execute(
                "SELECT last_ts FROM rssi_hist_keys WHERE node_id=? AND key=?",
                ("tb-x704v", "w:aa:bb:cc:00:01"),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertAlmostEqual(row[0], now - 60.0)
        finally:
            conn.close()

        # Idempotent backfill on a pre-populated legacy DB lacking rssi_hist_keys
        legacy_path = os.path.join(self.tmpdir, "legacy_backfill.db")
        lconn = sqlite3.connect(legacy_path)
        try:
            lconn.execute("CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL)")
            now = 1_750_000_000.0
            lconn.executemany(
                "INSERT INTO rssi_hist(key, ts, v) VALUES (?,?,?)",
                [
                    ("w:01", now - 300.0, -70.0),
                    ("w:01", now - 120.0, -68.0),
                    ("w:02", now - 500.0, -75.0),
                ],
            )
            lconn.commit()

            rfdb_fleet.migrate_rfdb_node_provenance(lconn, default_node_id="tb-x704v")
            backfilled = lconn.execute(
                "SELECT node_id, key, last_ts FROM rssi_hist_keys ORDER BY key"
            ).fetchall()
            self.assertEqual(
                backfilled,
                [
                    ("tb-x704v", "w:01", now - 120.0),
                    ("tb-x704v", "w:02", now - 500.0),
                ],
            )
            # Re-running migration is a safe idempotent no-op
            rfdb_fleet.migrate_rfdb_node_provenance(lconn, default_node_id="tb-x704v")
            after_second = lconn.execute(
                "SELECT node_id, key, last_ts FROM rssi_hist_keys ORDER BY key"
            ).fetchall()
            self.assertEqual(after_second, backfilled)
        finally:
            lconn.close()

    def test_prune_db_removes_stale_rssi_hist_keys_alongside_rssi_hist(self):
        now = 1_750_000_000.0
        day = 86400.0
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                [
                    ("w:stale_only", now - 9 * day, -80.0, "tb-x704v"),
                    ("w:mixed", now - 9 * day, -82.0, "tb-x704v"),
                    ("w:mixed", now - 1 * day, -62.0, "tb-x704v"),
                    ("w:fresh_only", now - 60.0, -55.0, "scout"),
                ],
            )
            conn.commit()

            ok = rf_collector.prune_db(conn, now=now)
            self.assertTrue(ok)

            remaining_keys = [
                (r[0], r[1])
                for r in conn.execute(
                    "SELECT node_id, key FROM rssi_hist_keys ORDER BY key"
                ).fetchall()
            ]
            self.assertEqual(
                remaining_keys,
                [("scout", "w:fresh_only"), ("tb-x704v", "w:mixed")],
            )
            remaining_hist_keys = {
                r[0] for r in conn.execute("SELECT DISTINCT key FROM rssi_hist").fetchall()
            }
            self.assertEqual(remaining_hist_keys, {"w:fresh_only", "w:mixed"})
        finally:
            conn.close()

    def test_multinode_global_and_node_scoped_hists_parity_and_plan(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # 10 shared keys seen on both tb-x704v and scout (most recent)
            for k in range(10):
                key = f"w:shared:00:00:00:{k:02x}"
                for step in range(6):
                    ts = float(now - 60 - step * 600 - k)
                    rows.append((key, ts, float(-60 - k), "tb-x704v"))
                    rows.append((key, ts - 15.0, float(-64 - k), "scout"))
            # 55 tb-x704v-only keys and 55 scout-only keys
            for k in range(55):
                key_a = f"w:local:00:00:00:{k:02x}"
                key_b = f"w:scout:00:00:00:{k:02x}"
                for step in range(4):
                    rows.append((key_a, float(now - 300 - step * 900 - k * 2), float(-70 - (k % 10)), "tb-x704v"))
                    rows.append((key_b, float(now - 301 - step * 900 - k * 2), float(-72 - (k % 10)), "scout"))
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()

            # Check EXPLAIN QUERY PLAN for both global and node-scoped bucketed queries
            t0 = now - 1440 * 60
            for nid, expected_idx in (
                (None, "idx_rssi_hist_keys_last_ts"),
                ("scout", "idx_rssi_hist_keys_node_last_ts"),
            ):
                sql, params = deck_server._hists_query_spec(1440, t0, node_id=nid)
                plan_text = "\n".join(
                    row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
                )
                self.assertIn(expected_idx, plan_text)
                self.assertIn("idx_rssi_hist_key_ts", plan_text)
                self.assertNotIn("SCAN rssi_hist", plan_text)
                self.assertNotIn("MATERIALIZE", plan_text)

            # Verify exact parity against legacy reference SQL for global and both nodes
            for nid in (None, "tb-x704v", "scout"):
                actual = deck_server.query_hists(conn, mins=1440, now=now, node_id=nid)
                ref_sql, ref_params = deck_server._hists_query_spec(
                    1440, t0, node_id=nid, legacy=True
                )
                expected = {}
                for k, ts, v in conn.execute(ref_sql, ref_params):
                    expected.setdefault(k, []).append([round(ts), v])
                self.assertEqual(len(actual), 60)
                self.assertEqual(actual, expected)
        finally:
            conn.close()

    def test_legacy_readonly_db_without_rssi_hist_keys_falls_back_gracefully(self):
        now = int(time.time())
        legacy_path = os.path.join(self.tmpdir, "legacy_ro.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript(
                """
                CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL, node_id TEXT NOT NULL DEFAULT 'tb-x704v');
                CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
                CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
                CREATE INDEX idx_rssi_hist_node_ts ON rssi_hist(node_id, ts);
                """
            )
            rows = []
            for k in range(70):
                nid = "scout" if k % 2 == 0 else "tb-x704v"
                for step in range(4):
                    rows.append((f"w:leg:00:00:00:{k:02x}", float(now - 60 - step * 600 - k), -68.0, nid))
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        ro_conn = sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True)
        try:
            global_out = deck_server.query_hists(ro_conn, mins=1440, now=now)
            self.assertEqual(len(global_out), 60)
            scout_out = deck_server.query_hists(ro_conn, mins=1440, now=now, node_id="scout")
            self.assertEqual(len(scout_out), 35)
            for k, pts in scout_out.items():
                self.assertEqual(len(pts), 4)
                tss = [p[0] for p in pts]
                self.assertEqual(tss, sorted(tss))
        finally:
            ro_conn.close()

    def test_high_cardinality_3000_transient_keys_parity_single_query_and_plan(self):
        """3,000 transient keys + 60 persistent keys: exact parity, 1 SQLite query, indexed plan."""
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # 60 persistent keys with recent samples across 24h
            for step in range(48):
                ts = float(now - 60 - step * 1800)
                for k in range(60):
                    rows.append((f"w:aa:bb:cc:dd:{k:02x}", ts, float(-70 + ((k + step) % 15))))
            # 3,000 transient keys seen earlier in the 24h window
            for k in range(3000):
                base_ts = float(now - 7200 - (k * 20))
                key = f"w:11:22:33:{k // 256:02x}:{k % 256:02x}"
                rows.append((key, base_ts, -84.0))
                rows.append((key, base_ts - 360.0, -86.0))
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()

            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rssi_hist_keys").fetchone()[0],
                3060,
            )

            t0 = now - 1440 * 60
            sql, params = deck_server._hists_query_spec(1440, t0)
            plan_text = "\n".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            self.assertIn("idx_rssi_hist_keys_last_ts", plan_text)
            self.assertIn("idx_rssi_hist_key_ts", plan_text)
            self.assertNotIn("SCAN rssi_hist", plan_text)
            self.assertNotIn("MATERIALIZE", plan_text)

            # Reference parity against legacy direct-table query
            actual = deck_server.query_hists(conn, mins=1440, now=now)
            ref_sql, ref_params = deck_server._hists_query_spec(1440, t0, legacy=True)
            expected = {}
            for k, ts, v in conn.execute(ref_sql, ref_params):
                expected.setdefault(k, []).append([round(ts), v])
            self.assertEqual(len(actual), 60)
            self.assertEqual(set(actual.keys()), {f"w:aa:bb:cc:dd:{k:02x}" for k in range(60)})
            self.assertEqual(actual, expected)
        finally:
            conn.close()

        # Verify /api/hists?mins=1440 executes strictly 1 SQLite query end-to-end
        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db
        raw = self._get_raw("/api/hists?mins=1440")
        self.assertEqual(
            len(traced),
            1,
            f"Expected 1 SQLite query for 3,060-key /api/hists?mins=1440, got {len(traced)}: {traced}",
        )
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(data), 60)

    def test_non_uniform_bursty_and_edge_clustered_buckets_emit_fixed_grid_timestamps(self):
        """Non-uniform/bursty samples across adjacent 5m buckets must keep max_gap <= 300s, legacy parity, and indexed plan."""
        now = int(time.time())
        t0 = now - 1440 * 60
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # Key 1 (tb-x704v): alternating early-edge and late-edge clusters across 8 adjacent 5m buckets,
            # plus a bursty bucket and a sample right at `now` (clamped to final bucket `now - 300`).
            key_edge = "w:ed:ge:00:00:00:01"
            edge_offsets_per_bucket = [
                (0, [1.0, 2.0]),            # start of bucket 0 (near -1440m)
                (1, [295.0, 299.0]),        # end of bucket 1 (would be ~595s after bucket 0 under AVG(ts))
                (2, [3.0]),                 # start of bucket 2
                (3, [290.0, 294.0, 298.0]), # burst at end of bucket 3
                (4, [5.0, 12.0, 18.0]),     # burst at start of bucket 4
                (5, [285.0, 299.0]),        # end of bucket 5
                (286, [2.0]),               # start of penultimate bucket (now - 600)
                (287, [298.0, 300.0]),      # end of final bucket + exact `now` (clamped to bkt=287 -> now - 300)
            ]
            for bkt, offsets in edge_offsets_per_bucket:
                for idx, off in enumerate(offsets):
                    rows.append((key_edge, float(t0 + bkt * 300 + off), float(-70 - idx), "tb-x704v"))

            # Key 2 (scout): continuous 24h emitter with alternating 1s / 299s offsets in every bucket
            key_cont = "w:ed:ge:00:00:00:02"
            for bkt in range(288):
                off = 1.0 if (bkt % 2 == 0) else 299.0
                rows.append((key_cont, float(t0 + bkt * 300 + off), float(-65 - (bkt % 5)), "scout"))

            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()

            # 1. Verify indexed EXPLAIN QUERY PLAN for both global and node-scoped bucketed queries
            for nid, expected_idx in (
                (None, "idx_rssi_hist_keys_last_ts"),
                ("tb-x704v", "idx_rssi_hist_keys_node_last_ts"),
                ("scout", "idx_rssi_hist_keys_node_last_ts"),
            ):
                sql, params = deck_server._hists_query_spec(1440, t0, node_id=nid)
                plan_text = "\n".join(
                    row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
                )
                self.assertIn(expected_idx, plan_text)
                self.assertIn("idx_rssi_hist_key_ts", plan_text)
                self.assertNotIn("SCAN rssi_hist", plan_text)
                self.assertNotIn("MATERIALIZE", plan_text)

            # 2. Verify fixed bucket-start grid, max_gap <= 300s, and exact parity with legacy SQL
            for nid in (None, "tb-x704v", "scout"):
                actual = deck_server.query_hists(conn, mins=1440, now=now, node_id=nid)
                ref_sql, ref_params = deck_server._hists_query_spec(
                    1440, t0, node_id=nid, legacy=True
                )
                expected = {}
                for k, ts, v in conn.execute(ref_sql, ref_params):
                    expected.setdefault(k, []).append([round(ts), v])
                self.assertEqual(actual, expected, f"Legacy parity mismatch for node_id={nid}")

            global_hists = deck_server.query_hists(conn, mins=1440, now=now)
            # Continuous edge-clustered emitter must have all 288 buckets spaced by exactly 300s
            cont_pts = global_hists[key_cont]
            self.assertEqual(len(cont_pts), 288)
            cont_tss = [p[0] for p in cont_pts]
            self.assertEqual(cont_tss[0], t0)
            self.assertEqual(cont_tss[-1], now - 300)
            cont_gaps = [cont_tss[i + 1] - cont_tss[i] for i in range(len(cont_tss) - 1)]
            self.assertLessEqual(max(cont_gaps), 300)
            self.assertEqual(set(cont_gaps), {300})

            # Adjacent populated buckets for edge/burst emitter must sit on exact bucket-start grid
            edge_pts = global_hists[key_edge]
            expected_edge_tss = [t0 + bkt * 300 for bkt, _ in edge_offsets_per_bucket]
            self.assertEqual([p[0] for p in edge_pts], expected_edge_tss)
            # First 6 buckets are adjacent (0..5) and last 2 are adjacent (286..287)
            for i in (0, 1, 2, 3, 4, 6):
                self.assertEqual(edge_pts[i + 1][0] - edge_pts[i][0], 300)
            # Final bucket clamped to now - 300
            self.assertEqual(edge_pts[-1][0], now - 300)
        finally:
            conn.close()

        # 3. Verify /api/hists?mins=1440 executes strictly 1 SQLite query end-to-end
        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db
        raw = self._get_raw("/api/hists?mins=1440")
        self.assertEqual(
            len(traced),
            1,
            f"Expected 1 SQLite query for /api/hists?mins=1440, got {len(traced)}: {traced}",
        )
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(set(data.keys()), {key_edge, key_cont})
        cont_api_tss = [p[0] for p in data[key_cont]]
        max_api_gap = max(cont_api_tss[i + 1] - cont_api_tss[i] for i in range(len(cont_api_tss) - 1))
        self.assertLessEqual(max_api_gap, 300)


if __name__ == "__main__":
    unittest.main()
