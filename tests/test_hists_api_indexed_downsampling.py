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


if __name__ == "__main__":
    unittest.main()
