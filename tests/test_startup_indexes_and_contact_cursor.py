#!/usr/bin/env python3
"""Tests for startup SQLite indexes, EXPLAIN QUERY PLAN verification, and single-cursor contact_api."""

import datetime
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
import lte_decode  # noqa: E402
import rf_collector  # noqa: E402
import rfdb_fleet  # noqa: E402


def _init_startup_db(db_path):
    """Initialize rf.db via startup DDL only (db_init + _RFDB_SCHEMA), without running prune_db."""
    orig_db = rf_collector.DB
    rf_collector.DB = db_path
    try:
        conn = rf_collector.db_init()
    finally:
        rf_collector.DB = orig_db
    try:
        for ddl in lte_decode._RFDB_SCHEMA:
            conn.execute(ddl)
        rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id=rfdb_fleet.get_local_node_id())
        conn.commit()
    finally:
        conn.close()


def _index_names(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA index_list({table})").fetchall()}


def _index_columns(conn, index_name):
    return [row[2] for row in conn.execute(f'PRAGMA index_info("{index_name}")').fetchall()]


class TestStartupIndexesAndContactCursor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_startup_idx_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_startup_db(self.db_path)

        self.token = "test-startup-idx-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_graph_snapshot_cache(("contact", "hists", "meta"))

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
        deck_server.invalidate_graph_snapshot_cache(("contact", "hists", "meta"))
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_startup_ddl_creates_all_required_indexes_before_prune_idempotently(self):
        # Run startup DDL a second time to verify idempotency.
        _init_startup_db(self.db_path)

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertIn("idx_rssi_hist_key_ts", _index_names(conn, "rssi_hist"))
            self.assertEqual(_index_columns(conn, "idx_rssi_hist_key_ts"), ["key", "ts"])

            wifi_idxs = _index_names(conn, "wifi")
            self.assertIn("idx_wifi_last", wifi_idxs)
            self.assertIn("idx_wifi_mhz_bssid", wifi_idxs)
            self.assertEqual(_index_columns(conn, "idx_wifi_mhz_bssid"), ["mhz", "bssid"])

            events_idxs = _index_names(conn, "events")
            self.assertIn("idx_events_kind_ts", events_idxs)
            self.assertEqual(_index_columns(conn, "idx_events_kind_ts"), ["kind", "ts"])
            self.assertIn("idx_events_kind_data", events_idxs)

            self.assertIn("idx_gnss_ts", _index_names(conn, "gnss"))
            self.assertIn("idx_cells_ts", _index_names(conn, "cells"))

            # watch and notes have PRIMARY KEY(key) autoindex
            self.assertTrue(rf_collector._table_has_key_pk(conn, "watch"))
            self.assertTrue(rf_collector._table_has_key_pk(conn, "notes"))

            # LTE and manifest tables from _RFDB_SCHEMA
            rm_idxs = _index_names(conn, "ring_manifest")
            self.assertIn("idx_ring_manifest_ts", rm_idxs)
            self.assertIn("idx_ring_manifest_ts_path", rm_idxs)
            self.assertEqual(_index_columns(conn, "idx_ring_manifest_ts_path"), ["ts", "path"])

            self.assertIn("idx_sib1_ts", _index_names(conn, "sib1"))
            self.assertIn("idx_sib1_pci_ts", _index_names(conn, "sib1"))
            self.assertIn("idx_phy_ts", _index_names(conn, "phy"))
            self.assertIn("idx_mib_ts", _index_names(conn, "mib"))
            self.assertIn("idx_paging_ts", _index_names(conn, "paging"))
        finally:
            conn.close()

    def test_explain_query_plan_uses_indexes_for_hot_queries_at_startup(self):
        now = time.time()
        nid = rfdb_fleet.get_local_node_id()
        conn = sqlite3.connect(self.db_path)
        try:
            # Seed enough rows so SQLite cost model reflects realistic table sizes
            conn.executemany(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (f"aa:bb:cc:dd:00:{i:02x}", f"AP-{i}", 6, 2437 if i % 2 == 0 else 5180, -60, "WPA2", "V", now - 5000, now - i, nid)
                    for i in range(60)
                ],
            )
            conn.executemany(
                "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)",
                [(f"w:aa:bb:cc:dd:00:{i % 20:02x}", now - i * 10.0, -62.0, nid) for i in range(200)],
            )
            conn.executemany(
                "INSERT INTO events(ts,src,kind,data,node_id) VALUES (?,?,?,?,?)",
                [(now - i * 10.0, "wifi", "NEW_BSSID" if i % 2 == 0 else "OTHER", f"aa:bb:cc:dd:00:{i % 20:02x}", nid) for i in range(100)],
            )
            conn.executemany(
                "INSERT INTO cells(ts,sim,data,node_id) VALUES (?,?,?,?)",
                [(now - i * 10.0, "sim0", "[]", nid) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0,node_id) VALUES (?,?,?,?,?,?,?)",
                [(now - i * 10.0, 1.0, 2.0, 3.0, 5, 30.0, nid) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO sib1(ts,pci,earfcn,data,node_id) VALUES (?,?,?,?,?)",
                [(now - i * 10.0, 100 + (i % 5), 5230, "{}", nid) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO ring_manifest(path,size,sha,ts,node_id) VALUES (?,?,?,?,?)",
                [(f"seg_{i:03d}.dlf", 1000, f"sha{i}", now - i * 10.0, nid) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO phy(ts,rssi,node_id) VALUES (?,?,?)",
                [(now - i * 10.0, -70, nid) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO mib(ts,json,node_id) VALUES (?,?,?)",
                [(now - i * 10.0, "{}", nid) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO paging(ts,n,recs,node_id) VALUES (?,?,?,?)",
                [(now - i * 10.0, 1, 2, nid) for i in range(50)],
            )
            conn.execute("INSERT INTO watch(key,ts) VALUES (?,?)", ("w:aa:bb:cc:dd:00:01", now))
            conn.execute("INSERT INTO notes(key,txt) VALUES (?,?)", ("w:aa:bb:cc:dd:00:01", "known"))
            conn.commit()

            checks = [
                ("vault_all", "SELECT path,size,sha,ts FROM ring_manifest ORDER BY ts DESC LIMIT 40", (), "idx_ring_manifest_ts"),
                ("atlas_rssi_count", "SELECT key,COUNT(*) FROM rssi_hist WHERE key IN ('w:aa:bb:cc:dd:00:01') GROUP BY key", (), "idx_rssi_hist_key_ts"),
                ("atlas_events_new_bssid", "SELECT data FROM events WHERE kind='NEW_BSSID'", (), "idx_events_kind_data"),
                ("events_kind_ts", "SELECT ts,data FROM events WHERE kind='OTHER' AND ts>?", (now - 3600,), "idx_events_kind_ts"),
                ("lte_truth_cells", "SELECT ts,sim,data FROM cells WHERE ts>? ORDER BY ts", (now - 86400,), "idx_cells_ts"),
                ("lte_truth_mib", "SELECT ts,json FROM mib ORDER BY ts DESC LIMIT 1", (), "idx_mib_ts"),
                ("hist_bundle_phy", "SELECT ts,rssi FROM phy WHERE ts>? ORDER BY ts", (now - 86400,), "idx_phy_ts"),
                ("s2_bundle_sib1", "SELECT pci, data FROM (SELECT pci,data FROM sib1 ORDER BY ts DESC LIMIT 40)", (), "idx_sib1_ts"),
                ("s2_bundle_wifi_rows", "SELECT bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last FROM wifi ORDER BY last DESC LIMIT 24", (), "idx_wifi_last"),
                ("s2_bundle_cells_count", "SELECT COUNT(*) FROM cells", (), "idx_cells_ts"),
                ("s2_bundle_gnss_count", "SELECT COUNT(*) FROM gnss", (), "idx_gnss_ts"),
                ("modem_log_phy", "SELECT ts,rssi FROM phy ORDER BY ts DESC LIMIT 1", (), "idx_phy_ts"),
                ("modem_log_mib", "SELECT ts,json FROM mib ORDER BY ts DESC LIMIT 1", (), "idx_mib_ts"),
                ("paging_ts", "SELECT ts,n,recs FROM paging WHERE ts>? ORDER BY ts", (now - 3600,), "idx_paging_ts"),
                ("contact_rssi_hist", "SELECT ts, v FROM rssi_hist WHERE key = ? ORDER BY ts DESC", ("w:aa:bb:cc:dd:00:01",), "idx_rssi_hist_key_ts"),
                ("contact_notes", "SELECT txt FROM notes WHERE key=?", ("w:aa:bb:cc:dd:00:01",), "sqlite_autoindex_notes_1"),
                ("contact_watch", "SELECT ts FROM watch WHERE key=?", ("w:aa:bb:cc:dd:00:01",), "sqlite_autoindex_watch_1"),
                (
                    "meta_api_occ",
                    "SELECT CASE WHEN CAST(mhz AS INTEGER) > 4900 THEN '5G' "
                    "WHEN CAST(mhz AS INTEGER) > 2485 THEN 'SUB5' ELSE '2.4G' END, "
                    "COUNT(DISTINCT LOWER(bssid)) FROM wifi "
                    "WHERE mhz IS NOT NULL AND CAST(mhz AS INTEGER) > 0 GROUP BY 1",
                    (),
                    "idx_wifi_mhz_bssid",
                ),
                ("hists_full", deck_server._HISTS_FULL_SQL, (now - 2400, 60, now - 2400), "idx_rssi_hist_key_ts"),
            ]

            for label, sql, params, expected_idx in checks:
                plan_text = "\n".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))
                self.assertIn(
                    expected_idx,
                    plan_text,
                    f"Query {label!r} did not use expected index {expected_idx!r}:\n{plan_text}",
                )
        finally:
            conn.close()

    def test_contact_api_executes_single_rssi_hist_query_and_matches_reference_semantics(self):
        now_ts = time.time()
        now_lt = time.localtime(now_ts)
        today = datetime.date(now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday)
        start_day = today - datetime.timedelta(days=6)
        start_mid = time.mktime((start_day.year, start_day.month, start_day.day, 0, 0, 0, 0, 0, -1))

        bssid_mixed = "aa:bb:cc:dd:ee:01"
        key_mixed = f"w:{bssid_mixed}"
        bssid_old_only = "aa:bb:cc:dd:ee:02"
        key_old_only = f"w:{bssid_old_only}"
        bssid_dense = "aa:bb:cc:dd:ee:03"
        key_dense = f"w:{bssid_dense}"

        conn = sqlite3.connect(self.db_path)
        try:
            # Case 1: Mixed recent (3 active days) + pre-prune rows (> 7 days old), total < 720
            mixed_rows = [
                (key_mixed, start_mid - 86400 * 2, -82.0),  # pre-prune (>7d)
                (key_mixed, start_mid - 1.0, -80.0),  # 1s before 7d start midnight (excluded from active_days_7d)
                (key_mixed, start_mid, -75.0),  # day 1
                (key_mixed, start_mid + 86400 * 2 + 3600, -70.0),  # day 2
                (key_mixed, now_ts - 60.0, -60.0),  # day 3 (today)
            ]
            # Case 2: Pre-prune rows ONLY (800 rows older than 7 days -> 720 hist, 0 active_days_7d)
            old_only_rows = [
                (key_old_only, start_mid - 3600.0 - i * 60.0, float(-90 + (i % 20)))
                for i in range(800)
            ]
            # Case 3: Dense recent (> 720 rows in today alone) + rows on 2 earlier days within 7d
            dense_rows = [
                (key_dense, start_mid + 120.0, -77.0),  # day 1 (older than the latest 720 rows)
                (key_dense, start_mid + 86400 * 3 + 120.0, -73.0),  # day 2
                (key_dense, start_mid - 7200.0, -88.0),  # pre-prune (>7d, should NOT be counted)
            ] + [
                (key_dense, now_ts - i * 2.0, float(-65 + (i % 10)))
                for i in range(750)
            ]

            conn.executemany("INSERT INTO rssi_hist(key,ts,v) VALUES (?,?,?)", mixed_rows + old_only_rows + dense_rows)
            conn.commit()

            # Direct helper parity check against _count_active_days_7d
            for key in (key_mixed, key_old_only, key_dense, "w:ff:ff:ff:ff:ff:ff"):
                hist, active = deck_server._query_contact_rssi_hist(conn, key, now=now_ts)
                ref_active = deck_server._count_active_days_7d(conn, key, now=now_ts)
                ref_hist = [
                    [round(ts), v]
                    for ts, v in conn.execute(
                        "SELECT ts, v FROM rssi_hist WHERE key = ? ORDER BY ts DESC LIMIT 720",
                        (key,),
                    )
                ]
                ref_hist.reverse()
                self.assertEqual(active, ref_active, f"active_days_7d mismatch for {key}")
                self.assertEqual(hist, ref_hist, f"hist mismatch for {key}")
        finally:
            conn.close()

        # Verify HTTP /api/contact executes exactly 1 SQLite query touching rssi_hist
        traced = []

        def tracked_s2_db():
            c = self._orig_s2_db()
            c.set_trace_callback(traced.append)
            return c

        deck_server.s2_db = tracked_s2_db

        for key, expected_len, expected_active in (
            (key_mixed, 5, 3),
            (key_old_only, 720, 0),
            (key_dense, 720, 3),
            ("w:00:00:00:00:00:00", 0, 0),
        ):
            deck_server.invalidate_graph_snapshot_cache(("contact",))
            traced.clear()
            body = self._get(f"/api/contact?key={key}")
            rssi_queries = [q for q in traced if "rssi_hist" in q.lower()]
            self.assertEqual(
                len(rssi_queries),
                1,
                f"Expected exactly 1 rssi_hist query for {key}, got {len(rssi_queries)}: {rssi_queries}",
            )
            self.assertEqual(len(body["hist"]), expected_len, key)
            self.assertEqual(body["active_days_7d"], expected_active, key)

    def test_hists_api_max_two_queries_and_empty_db(self):
        # Empty DB returns {} cleanly
        self.assertEqual(self._get("/api/hists?mins=40"), {})

        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        try:
            rows = [
                (f"w:aa:bb:cc:01:00:{k:02x}", float(now - i * 30 - k), float(-70 + (k % 15)))
                for k in range(65)
                for i in range(10)
            ]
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
        deck_server.invalidate_graph_snapshot_cache(("hists",))
        data = self._get("/api/hists?mins=40")
        self.assertLessEqual(len(traced), 2, f"Expected <=2 SQL queries, got {len(traced)}: {traced}")
        self.assertEqual(len(data), 60)

    def test_migrate_rfdb_node_provenance_upgrades_legacy_db_with_new_indexes(self):
        legacy_path = os.path.join(self.tmpdir, "legacy_rf.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript(
                """
                CREATE TABLE wifi(bssid TEXT PRIMARY KEY,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
                  cipher TEXT,vendor TEXT,first REAL,last REAL);
                CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
                CREATE TABLE cells(ts REAL,sim TEXT,data TEXT);
                CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL);
                CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
                CREATE TABLE sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT);
                CREATE TABLE ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL);
                CREATE TABLE phy(ts REAL,rssi INTEGER);
                CREATE TABLE mib(ts REAL,json TEXT);
                CREATE TABLE paging(ts REAL,n INTEGER,recs INTEGER);
                """
            )
            rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id="tb-x704v")
            self.assertIn("idx_wifi_mhz_bssid", _index_names(conn, "wifi"))
            self.assertIn("idx_events_kind_ts", _index_names(conn, "events"))
            self.assertIn("idx_ring_manifest_ts_path", _index_names(conn, "ring_manifest"))
            self.assertIn("idx_sib1_ts", _index_names(conn, "sib1"))
            self.assertIn("idx_phy_ts", _index_names(conn, "phy"))
            self.assertIn("idx_mib_ts", _index_names(conn, "mib"))
            self.assertIn("idx_paging_ts", _index_names(conn, "paging"))
            self.assertIn("idx_cells_ts", _index_names(conn, "cells"))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
