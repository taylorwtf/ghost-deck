#!/usr/bin/env python3
"""Tests for 7-day Forensics heatmap aggregation (/api/fx_heat) and 1-minute waterfall bins."""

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
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402
import rfdb_fleet  # noqa: E402


def _init_collector_db(db_path):
    orig_db = rf_collector.DB
    rf_collector.DB = db_path
    try:
        conn = rf_collector.db_init()
        conn.close()
    finally:
        rf_collector.DB = orig_db


class TestForensicsHistoryApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_fx_heat_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_collector_db(self.db_path)

        self.token = "test-fx-heat-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_graph_snapshot_cache(("fx_heat", "hists"))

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
        deck_server.invalidate_graph_snapshot_cache(("fx_heat", "hists"))
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, authed=True):
        headers = {"Authorization": f"Bearer {self.token}"} if authed else {}
        req = urllib.request.Request(self.base_url + path, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_query_fx_heat_uses_covering_index_single_query_and_covers_7_days(self):
        now = float(int(time.time() // 3600) * 3600 - 1800)
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            expected_by_hour = {}
            # Seed samples across all 7 days (days 0..6 ago)
            for d in range(7):
                for h_off in (0, 6, 12, 18):
                    ts = now - d * 86400.0 - h_off * 3600.0
                    if ts < now - 7 * 86400.0 or ts > now:
                        continue
                    hr_epoch = int(ts // 3600) * 3600
                    cnt = d + 1
                    for k in range(cnt):
                        rows.append((f"w:aa:bb:{d:02x}:{h_off:02x}:00:{k:02x}", ts + k, -65.0))
                    expected_by_hour[hr_epoch] = expected_by_hour.get(hr_epoch, 0) + cnt
            # Out-of-window rows: older than 7 days and in the future
            rows.append(("w:ff:ff:ff:ff:ff:01", now - 8 * 86400.0, -70.0))
            rows.append(("w:ff:ff:ff:ff:ff:02", now + 3600.0, -55.0))
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()

            # Verify EXPLAIN QUERY PLAN uses idx_rssi_hist_ts without scanning rssi_hist
            sql, params = deck_server._fx_heat_query_spec(7, now)
            plan_text = "\n".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            self.assertIn("idx_rssi_hist_ts", plan_text)
            self.assertNotIn("SCAN rssi_hist", plan_text)

            res = deck_server.query_fx_heat(conn, days=7, now=now)
            self.assertEqual(res["days"], 7)
            expected_hours = [[hr, expected_by_hour[hr]] for hr in sorted(expected_by_hour)]
            self.assertEqual(res["hours"], expected_hours)
            # Verify all 7 distinct 24h day bands are represented
            distinct_days = {int((now - hr) // 86400) for hr, _ in res["hours"]}
            self.assertGreaterEqual(len(distinct_days), 7)
        finally:
            conn.close()

        # Verify HTTP endpoint executes strictly 1 SQLite query and emits compact JSON
        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db
        deck_server.invalidate_graph_snapshot_cache(("fx_heat",))
        status, raw = self._get("/api/fx_heat?days=7")
        self.assertEqual(status, 200)
        self.assertEqual(len(traced), 1, f"Expected 1 SQLite query, got {len(traced)}: {traced}")
        text = raw.decode("utf-8")
        self.assertNotIn(": ", text)
        self.assertNotIn(", ", text)
        payload = json.loads(text)
        self.assertEqual(payload["days"], 7)
        self.assertGreaterEqual(len(payload["hours"]), 20)

    def test_fx_heat_empty_db_clamping_and_auth(self):
        # Unauthenticated request is rejected
        status_unauth, _ = self._get("/api/fx_heat?days=7", authed=False)
        self.assertEqual(status_unauth, 401)

        # Empty DB returns {"days": 7, "hours": []}
        status, raw = self._get("/api/fx_heat")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8")), {"days": 7, "hours": []})

        # Clamping: 0 -> 1, 99 -> 7, invalid -> 7
        for qs, expected_days in (("days=0", 1), ("days=-5", 1), ("days=3", 3), ("days=99", 7), ("days=bad", 7)):
            st, body = self._get(f"/api/fx_heat?{qs}")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body.decode("utf-8")), {"days": expected_days, "hours": []})

    def test_fx_heat_node_id_filtering_and_indexed_plan(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        try:
            rfdb_fleet.migrate_rfdb_node_provenance(conn)
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)",
                [
                    ("w:11:11:11:11:11:01", now - 60.0, -60.0, "scout"),
                    ("w:11:11:11:11:11:02", now - 3 * 86400.0, -62.0, "scout"),
                    ("w:22:22:22:22:22:01", now - 60.0, -55.0, "alpha"),
                ],
            )
            conn.commit()

            sql, params = deck_server._fx_heat_query_spec(7, now, has_node=True, node_id="scout")
            plan_text = "\n".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            self.assertIn("idx_rssi_hist_node_ts", plan_text)
            self.assertNotIn("SCAN rssi_hist", plan_text)
        finally:
            conn.close()

        st_scout, raw_scout = self._get("/api/fx_heat?days=7&node_id=scout")
        self.assertEqual(st_scout, 200)
        d_scout = json.loads(raw_scout.decode("utf-8"))
        self.assertEqual(sum(cnt for _, cnt in d_scout["hours"]), 2)

        st_bad, raw_bad = self._get("/api/fx_heat?days=7&node_id=../etc")
        self.assertEqual(st_bad, 400)
        self.assertEqual(json.loads(raw_bad.decode("utf-8"))["err"], "invalid_node_id")

    def test_hists_mins_60_returns_60_one_minute_buckets(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            key = "w:aa:bb:cc:dd:ee:01"
            rows = [(key, float(now - m * 60 - 10), float(-55 - (m % 20))) for m in range(60)]
            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        status, raw = self._get("/api/hists?mins=60")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        pts = data["w:aa:bb:cc:dd:ee:01"]
        self.assertEqual(len(pts), 60)
        gaps = [pts[i + 1][0] - pts[i][0] for i in range(len(pts) - 1)]
        self.assertEqual(set(gaps), {60})


if __name__ == "__main__":
    unittest.main()
