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

    def test_size_cap_pruning_preserves_surviving_rssi_hist_keys_and_hists_parity(self):
        """Size-cap pruning evicting rssi_hist batches must not wipe surviving rssi_hist_keys."""
        now = 1_750_000_000.0
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # 50 active keys across 2 nodes: 300 samples each over 24h (15,000 rows)
            for k in range(50):
                nid = "tb-x704v" if k < 30 else "scout"
                key = f"w:cap:00:00:00:{k:02x}"
                for step in range(300):
                    # Dense samples within 24h, including recent points inside 40m
                    ts = now - 60.0 - step * 240.0 - (k % 10)
                    rows.append((key, ts, float(-65 - (k % 15)), nid))
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            initial_count = conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
            self.assertEqual(initial_count, 15000)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rssi_hist_keys").fetchone()[0],
                50,
            )

            db_bytes_before = os.path.getsize(self.db_path)
            ceiling = int(db_bytes_before * 0.6)
            ok = rf_collector.prune_db(
                conn,
                now=now,
                batch_size=2500,
                max_batches=10,
                max_db_bytes=ceiling,
                db_path=self.db_path,
            )
            self.assertTrue(ok)

            remaining_count = conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
            self.assertLess(remaining_count, initial_count)
            self.assertGreater(remaining_count, 0)

            surviving_pairs = set(
                conn.execute("SELECT DISTINCT node_id, key FROM rssi_hist").fetchall()
            )
            key_table_pairs = set(
                conn.execute("SELECT node_id, key FROM rssi_hist_keys").fetchall()
            )
            # Zero missing keys and zero phantom keys
            self.assertEqual(key_table_pairs, surviving_pairs)
            self.assertEqual(len(key_table_pairs), 50)

            # query_hists returns identical active contact sets for 40m/60m/360m/1440m
            # across global and node-scoped queries, and retains indexed plans
            for mins in (40, 60, 360, 1440):
                t0 = now - mins * 60
                for nid in (None, "tb-x704v", "scout"):
                    actual = deck_server.query_hists(conn, mins=mins, now=now, node_id=nid)
                    ref_sql, ref_params = deck_server._hists_query_spec(
                        mins, t0, node_id=nid, legacy=True
                    )
                    expected_keys = {r[0] for r in conn.execute(ref_sql, ref_params)}
                    self.assertEqual(
                        set(actual.keys()),
                        expected_keys,
                        f"Active contact mismatch for mins={mins}, node_id={nid}",
                    )
                    self.assertGreater(len(actual), 0)

            for nid, expected_idx in (
                (None, "idx_rssi_hist_keys_last_ts"),
                ("scout", "idx_rssi_hist_keys_node_last_ts"),
            ):
                sql, params = deck_server._hists_query_spec(1440, now - 1440 * 60, node_id=nid)
                plan_text = "\n".join(
                    row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
                )
                self.assertIn(expected_idx, plan_text)
        finally:
            conn.close()

    def test_size_cap_pruning_removes_phantom_rssi_hist_keys_when_contacts_evicted(self):
        """When size-cap pruning evicts all rows for older contacts, reconcile deletes their keys."""
        now = 1_750_000_000.0
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            # 25 older contacts (8h..12h ago, 240 rows each = 6,000 rows) that will be fully evicted
            for k in range(25):
                nid = "tb-x704v" if k < 15 else "scout"
                key = f"w:old:00:00:00:{k:02x}"
                for step in range(240):
                    ts = now - 8 * 3600.0 - step * 60.0 - k
                    rows.append((key, ts, -82.0, nid))
            # 45 recent active contacts (within last 30m, 40 rows each = 1,800 rows) that survive
            for k in range(45):
                nid = "tb-x704v" if k < 25 else "scout"
                key = f"w:act:00:00:00:{k:02x}"
                for step in range(40):
                    ts = now - 30.0 - step * 40.0 - (k % 5)
                    rows.append((key, ts, -62.0, nid))
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rssi_hist_keys").fetchone()[0],
                70,
            )

            db_bytes_before = os.path.getsize(self.db_path)
            # Ceiling tight enough to evict all 6,000 older rows while preserving recent 1,800 rows
            ceiling = int(db_bytes_before * 0.35)
            ok = rf_collector.prune_db(
                conn,
                now=now,
                batch_size=3000,
                max_batches=10,
                max_db_bytes=ceiling,
                db_path=self.db_path,
            )
            self.assertTrue(ok)

            surviving_pairs = set(
                conn.execute("SELECT DISTINCT node_id, key FROM rssi_hist").fetchall()
            )
            key_table_pairs = set(
                conn.execute("SELECT node_id, key FROM rssi_hist_keys").fetchall()
            )
            # At least some older contacts were completely evicted
            evicted_old = {
                f"w:old:00:00:00:{k:02x}" for k in range(25)
            } - {k for _, k in surviving_pairs}
            self.assertGreater(len(evicted_old), 0)

            # Zero phantom keys and zero missing keys in rssi_hist_keys
            self.assertEqual(key_table_pairs, surviving_pairs)
            for _, k in key_table_pairs:
                self.assertNotIn(k, evicted_old)

            # All surviving contacts match across 40m, 60m, 360m, 1440m
            for mins in (40, 60, 360, 1440):
                t0 = now - mins * 60
                for nid in (None, "tb-x704v", "scout"):
                    actual = deck_server.query_hists(conn, mins=mins, now=now, node_id=nid)
                    ref_sql, ref_params = deck_server._hists_query_spec(
                        mins, t0, node_id=nid, legacy=True
                    )
                    expected_keys = {r[0] for r in conn.execute(ref_sql, ref_params)}
                    self.assertEqual(set(actual.keys()), expected_keys)
        finally:
            conn.close()

    def test_ensure_rssi_hist_keys_repairs_partial_wipe_with_new_inserts_and_orphans(self):
        """Startup ensure_rssi_hist_keys must recover missing keys even when new rows exist."""
        import rfdb_fleet

        now = 1_750_000_000.0
        conn = sqlite3.connect(self.db_path)
        try:
            rows = []
            for k in range(30):
                nid = "tb-x704v" if k < 20 else "scout"
                key = f"w:rec:00:00:00:{k:02x}"
                rows.append((key, now - 600.0 - k, -72.0, nid))
                rows.append((key, now - 120.0 - k, -66.0, nid))
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rssi_hist_keys").fetchone()[0],
                30,
            )

            # Simulate a partial wipe of rssi_hist_keys followed by a new sample insert
            conn.execute("DELETE FROM rssi_hist_keys WHERE key >= 'w:rec:00:00:00:0a'")
            conn.execute(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                ("w:new:00:00:00:ff", now - 10.0, -58.0, "tb-x704v"),
            )
            # Also inject a phantom key with no backing row in rssi_hist
            conn.execute(
                "INSERT INTO rssi_hist_keys(node_id, key, last_ts) VALUES (?,?,?)",
                ("tb-x704v", "w:phantom:00:00:00:01", now - 5.0),
            )
            conn.commit()

            # Non-empty rssi_hist_keys (10 surviving + 1 new + 1 phantom = 12), missing 20 keys
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM rssi_hist_keys").fetchone()[0],
                12,
            )

            repaired = rfdb_fleet.ensure_rssi_hist_keys(conn)
            conn.commit()
            self.assertTrue(repaired)

            expected = conn.execute(
                "SELECT node_id, key, MAX(ts) FROM rssi_hist "
                "GROUP BY node_id, key ORDER BY node_id, key"
            ).fetchall()
            actual = conn.execute(
                "SELECT node_id, key, last_ts FROM rssi_hist_keys ORDER BY node_id, key"
            ).fetchall()
            self.assertEqual(actual, expected)
            self.assertEqual(len(actual), 31)

            # Second call is an idempotent no-op
            repaired_again = rfdb_fleet.ensure_rssi_hist_keys(conn)
            self.assertFalse(repaired_again)

            # Verify reconcile_rssi_hist_keys orphan check uses idx_rssi_hist_key_ts
            reconcile_plan = "\n".join(
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN "
                    "DELETE FROM rssi_hist_keys "
                    "WHERE NOT EXISTS ("
                    "SELECT 1 FROM rssi_hist r "
                    "WHERE r.key = rssi_hist_keys.key "
                    "AND r.ts IS NOT NULL "
                    "AND +r.node_id = rssi_hist_keys.node_id"
                    ")"
                )
            )
            self.assertIn("idx_rssi_hist_key_ts", reconcile_plan)
            self.assertNotIn("SCAN rssi_hist\n", reconcile_plan)
        finally:
            conn.close()

if __name__ == "__main__":
    unittest.main()
