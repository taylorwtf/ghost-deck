#!/usr/bin/env python3
"""Tests for startup SQLite indexes, EXPLAIN QUERY PLAN, batched hists_api(), and single-cursor contact_api()."""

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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import ld_test  # noqa: E402
import lte_decode  # noqa: E402
import rf_collector  # noqa: E402


class _CountingConn:
    """SQLite connection proxy that records executed SQL statements."""

    def __init__(self, conn, log_list):
        self._conn = conn
        self._log = log_list

    def execute(self, sql, *args, **kwargs):
        self._log.append(sql)
        return self._conn.execute(sql, *args, **kwargs)

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


class TestStartupIndexesAndQueryPlans(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_idx_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rf_db = rf_collector.DB
        self._orig_lte_rfdb = lte_decode.RFDB
        self._orig_ld_rfdb = ld_test.RFDB
        rf_collector.DB = self.db_path
        lte_decode.RFDB = self.db_path
        ld_test.RFDB = self.db_path

    def tearDown(self):
        rf_collector.DB = self._orig_rf_db
        lte_decode.RFDB = self._orig_lte_rfdb
        ld_test.RFDB = self._orig_ld_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _index_map(self, conn):
        rows = conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
        ).fetchall()
        return {name: (tbl, sql) for name, tbl, sql in rows}

    def test_db_init_and_rfdb_schema_create_all_startup_indexes_before_prune(self):
        c = rf_collector.db_init()
        try:
            idx = self._index_map(c)
            expected_rf = {
                "idx_rssi_hist_ts",
                "idx_rssi_hist_key_ts",
                "idx_events_ts",
                "idx_events_kind_ts",
                "idx_cells_ts",
                "idx_wifi_last",
                "idx_wifi_mhz",
                "idx_watch_key",
                "idx_notes_key",
                "idx_gnss_ts",
            }
            for name in expected_rf:
                self.assertIn(name, idx, f"missing startup index {name} from db_init()")
        finally:
            c.close()

        # Re-running db_init() is idempotent
        c2 = rf_collector.db_init()
        c2.close()

        # Flushing via lte_decode._RFDB_SCHEMA creates all LTE/manifest indexes immediately
        now = time.time()
        flushed = lte_decode._flush_rfdb(
            sib1_rows=[(now, 10, 100, "{}")],
            manifest_rows=[("/tmp/ring0.dlf", 128, "deadbeef", now)],
            phy_rows=[(now, -75)],
            mib_rows=[(now, "{}")],
            paging_rows=[(now, 1, 2)],
            cells_rows=[(now, "sim0", "[]")],
        )
        self.assertTrue(flushed)

        conn = sqlite3.connect(self.db_path)
        try:
            idx = self._index_map(conn)
            expected_lte = {
                "idx_ring_manifest_ts_path",
                "idx_sib1_ts",
                "idx_phy_ts",
                "idx_mib_ts",
                "idx_paging_ts",
            }
            for name in expected_lte:
                self.assertIn(name, idx, f"missing startup index {name} from _RFDB_SCHEMA")

            # prune_db() remains idempotent on already-indexed databases
            self.assertTrue(rf_collector.prune_db(conn, now=now))
        finally:
            conn.close()

        # ld_test mirrors _RFDB_SCHEMA indexes
        self.assertEqual(ld_test._RFDB_SCHEMA, lte_decode._RFDB_SCHEMA)

    def test_explain_query_plan_uses_indexes_for_all_hot_queries_at_startup(self):
        c = rf_collector.db_init()
        c.close()
        now = time.time()
        lte_decode._flush_rfdb(
            sib1_rows=[(now, 10, 100, "{}")],
            manifest_rows=[("/tmp/ring0.dlf", 128, "deadbeef", now)],
            phy_rows=[(now, -75)],
            mib_rows=[(now, "{}")],
            paging_rows=[(now, 1, 2)],
            cells_rows=[(now, "sim0", "[]")],
        )

        hot_queries = {
            "vault": (
                "select path,size,sha,ts from ring_manifest order by ts desc limit 40",
                "idx_ring_manifest_ts_path",
            ),
            "atlas_wifi": (
                "select bssid,ssid,chan,mhz,rssi,first,last from wifi order by last desc limit 24",
                "idx_wifi_last",
            ),
            "atlas_rssi_group": (
                "select key,count(*) from rssi_hist group by key",
                "idx_rssi_hist_key_ts",
            ),
            "atlas_events": (
                "select data from events where kind='NEW_BSSID'",
                "idx_events_kind_ts",
            ),
            "lte_truth_cells": (
                "select ts,sim,data from cells where ts>0 order by ts",
                "idx_cells_ts",
            ),
            "lte_truth_mib": (
                "select ts,json from mib order by ts desc limit 1",
                "idx_mib_ts",
            ),
            "wifi_rows": (
                "select bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last from wifi order by last desc limit 24",
                "idx_wifi_last",
            ),
            "hist_bundle_phy": (
                "select ts,rssi from phy where ts>0 order by ts",
                "idx_phy_ts",
            ),
            "hist_bundle_cells": (
                "select ts,sim,data from cells where ts>0",
                "idx_cells_ts",
            ),
            "s2_bundle_sib1": (
                "SELECT pci, data FROM (SELECT pci,data FROM sib1 ORDER BY ts DESC LIMIT 40)",
                "idx_sib1_ts",
            ),
            "s2_bundle_cells_count": (
                "select count(*) from cells",
                "idx_cells_ts",
            ),
            "s2_bundle_gnss_count": (
                "select count(*) from gnss",
                "idx_gnss_ts",
            ),
            "insights_rssi_window": (
                "SELECT key,ts,v FROM rssi_hist WHERE ts>=0",
                "idx_rssi_hist_ts",
            ),
            "insights_older_check": (
                "SELECT 1 FROM rssi_hist WHERE key='w:aa' AND ts<100 LIMIT 1",
                "idx_rssi_hist_key_ts",
            ),
            "contact_rssi_single": (
                "SELECT ts,v FROM rssi_hist WHERE key='w:aa' ORDER BY ts DESC",
                "idx_rssi_hist_key_ts",
            ),
            "contact_notes": (
                "SELECT txt FROM notes WHERE key='w:aa'",
                "idx_notes_key",
            ),
            "contact_watch": (
                "SELECT ts FROM watch WHERE key='w:aa'",
                "idx_watch_key",
            ),
            "hists_top60": (
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)",
                "idx_rssi_hist_key_ts",
            ),
            "hists_batch": (
                "SELECT key,ts,v FROM rssi_hist WHERE key IN ('w:1','w:2','w:3') AND ts>=0 ORDER BY key, ts",
                "idx_rssi_hist_key_ts",
            ),
            "meta_occ": (
                'SELECT CASE WHEN mhz>4900 THEN "5G" WHEN mhz>2480 THEN "SUB5" ELSE "2.4G" END,COUNT(*) FROM wifi GROUP BY 1',
                "idx_wifi_mhz",
            ),
            "meta_pres": (
                "SELECT COUNT(DISTINCT key) FROM rssi_hist WHERE ts>0",
                "idx_rssi_hist_ts",
            ),
            "meta_hist_count": (
                "SELECT COUNT(*) FROM rssi_hist",
                "idx_rssi_hist_ts",
            ),
            "modem_log_phy": (
                "select ts,rssi from phy order by ts desc limit 1",
                "idx_phy_ts",
            ),
            "modem_log_sib1": (
                "select ts,pci,earfcn,data from sib1 order by ts desc limit 1",
                "idx_sib1_ts",
            ),
            "modem_log_mib": (
                "select ts,json from mib order by ts desc limit 1",
                "idx_mib_ts",
            ),
        }

        conn = sqlite3.connect(self.db_path)
        try:
            for label, (sql, expected_idx) in hot_queries.items():
                details = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
                joined = " | ".join(details)
                self.assertIn(
                    expected_idx,
                    joined,
                    f"{label} did not use expected index {expected_idx}: {joined}",
                )
                self.assertTrue(
                    "SEARCH " in joined or "USING INDEX " in joined or "USING COVERING INDEX " in joined,
                    f"{label} did not use indexed access: {joined}",
                )
        finally:
            conn.close()


class TestHistsAndContactApiBatching(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_api_batch_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rf_db = rf_collector.DB
        rf_collector.DB = self.db_path
        c = rf_collector.db_init()
        c.close()

        self.token = "test-batch-api-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        self.executed_sql = []
        orig_s2_db = self._orig_s2_db

        def _counting_s2_db():
            return _CountingConn(orig_s2_db(), self.executed_sql)

        deck_server.s2_db = _counting_s2_db

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.s2_db = self._orig_s2_db
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        rf_collector.DB = self._orig_rf_db
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_raw(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return resp.read().decode("utf-8")

    def test_hists_api_empty_returns_empty_json_with_single_query(self):
        self.executed_sql.clear()
        raw = self._get_raw("/api/hists?mins=40")
        self.assertEqual(raw, "{}")
        self.assertEqual(len(self.executed_sql), 1)

    def test_hists_api_batches_60_keys_in_at_most_2_queries_with_exact_parity(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        rows = []
        # Create 65 keys: top 55 have recent points in [now-2400, now],
        # next 5 have latest point older than 40 mins (should still appear as [] in top 60),
        # bottom 5 are outside top 60.
        for i in range(65):
            key = f"w:00:00:00:00:00:{i:02x}"
            if i < 55:
                base = now - 10 - i * 10
                # Insert out of order with fractional timestamps to verify ordering & rounding
                rows.append((key, base - 120.4, -70.0 - (i % 5)))
                rows.append((key, base - 60.6, -65.0 - (i % 5)))
                rows.append((key, base - 0.2, -60.0 - (i % 5)))
                # Also add a point older than 40 mins that must be excluded
                rows.append((key, now - 5000.0, -90.0))
            elif i < 60:
                # Latest sample is 2 hours ago (in top 60, but outside 40-min window)
                rows.append((key, now - 7200.0 - i, -80.0))
            else:
                # Very old keys outside top 60
                rows.append((key, now - 86400.0 - i, -85.0))
        conn.executemany("INSERT INTO rssi_hist(key, ts, v) VALUES (?, ?, ?)", rows)
        conn.commit()

        # Compute reference result using the legacy N+1 loop logic
        t0 = now - 40 * 60
        ref_keys = [
            r[0]
            for r in conn.execute(
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)"
            )
        ]
        ref_out = {}
        for k in ref_keys:
            ref_out[k] = [
                [round(ts), v]
                for ts, v in conn.execute(
                    "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>=? ORDER BY ts", (k, t0)
                )
            ]
        conn.close()

        self.executed_sql.clear()
        raw = self._get_raw("/api/hists?mins=40")
        data = json.loads(raw)

        self.assertLessEqual(len(self.executed_sql), 2)
        self.assertEqual(len(self.executed_sql), 2)
        self.assertEqual(len(data), 60)
        # Exact key order and exact per-key series parity
        self.assertEqual(list(data.keys()), list(ref_out.keys()))
        self.assertEqual(data, ref_out)
        # Verify the 5 stale keys in top 60 are present with empty lists
        for i in range(55, 60):
            self.assertEqual(data[f"w:00:00:00:00:00:{i:02x}"], [])

    def _reference_contact(self, conn, key, now):
        out = {"key": key, "hist": [], "facts": None, "note": "", "watch": False}
        if key.startswith("w:"):
            r = conn.execute(
                "SELECT bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last FROM wifi WHERE bssid=?",
                (key[2:],),
            ).fetchone()
            if r:
                out["facts"] = dict(
                    zip(("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"), r)
                )
        for ts, v in conn.execute(
            "SELECT ts,v FROM rssi_hist WHERE key=? ORDER BY ts DESC LIMIT 720", (key,)
        ):
            out["hist"].append([round(ts), v])
        out["hist"].reverse()
        n = conn.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
        if n:
            out["note"] = n[0]
        if conn.execute("SELECT ts FROM watch WHERE key=?", (key,)).fetchone():
            out["watch"] = True
        days = set()
        for ts, _v in conn.execute(
            "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>?", (key, now - 7 * 86400)
        ):
            days.add(time.strftime("%Y%m%d", time.localtime(ts)))
        out["active_days_7d"] = len(days)
        return out

    def test_contact_api_single_rssi_query_recent_and_pre_prune_rows(self):
        now = time.time()
        day = 86400.0
        conn = sqlite3.connect(self.db_path)

        # Case A: < 720 rows spanning both recent (<7d) and pre-prune (>7d) rows
        key_a = "w:aa:bb:cc:dd:ee:01"
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "TEST-A", 6, 2437, -55, "WPA2", "Vendor", now - 10 * day, now - 60),
        )
        conn.execute("INSERT INTO notes VALUES(?, ?)", (key_a, "office ap"))
        conn.execute("INSERT INTO watch VALUES(?, ?)", (key_a, now - 100))
        rows_a = [
            (key_a, now - 10 * day, -85.0),
            (key_a, now - 8 * day, -82.0),
            (key_a, now - 3 * day, -70.0),
            (key_a, now - 1 * day, -62.0),
            (key_a, now - 60.0, -55.0),
        ]
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows_a)

        # Case B: > 720 rows within 7 days PLUS pre-prune rows older than 7 days
        # (ensures active_days_7d includes days past the 720th newest sample, and stops before scanning old tail)
        key_b = "w:aa:bb:cc:dd:ee:02"
        rows_b = []
        # 750 recent samples on today (within 720 + 30 extra)
        for i in range(750):
            rows_b.append((key_b, now - 30 - i * 2.0, float(-60 - (i % 10))))
        # 5 more samples on 4 earlier distinct days within the 7-day window (all beyond top 720)
        for d in (1, 2, 4, 6):
            rows_b.append((key_b, now - d * day + 3600.0, -72.0))
        # 50 pre-prune samples older than 7 days (must NOT count toward active_days_7d)
        for i in range(50):
            rows_b.append((key_b, now - (8 + i) * day, -88.0))
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows_b)

        # Case C: > 720 rows all older than 7 days (pre-prune only)
        key_c = "w:aa:bb:cc:dd:ee:03"
        rows_c = [(key_c, now - 8 * day - i * 10.0, -80.0) for i in range(740)]
        conn.executemany("INSERT INTO rssi_hist VALUES(?, ?, ?)", rows_c)
        conn.commit()

        for key in (key_a, key_b, key_c):
            expected = self._reference_contact(conn, key, now)
            self.executed_sql.clear()
            raw = self._get_raw(f"/api/contact?key={key}")
            actual = json.loads(raw)

            rssi_queries = [s for s in self.executed_sql if "rssi_hist" in s]
            self.assertEqual(
                len(rssi_queries),
                1,
                f"expected exactly 1 rssi_hist query for {key}, got {rssi_queries}",
            )
            self.assertEqual(list(actual.keys()), list(expected.keys()))
            self.assertEqual(actual, expected)

        # Explicitly verify key_b counted days beyond the 720th sample and ignored >7d rows
        conn.close()


if __name__ == "__main__":
    unittest.main()
