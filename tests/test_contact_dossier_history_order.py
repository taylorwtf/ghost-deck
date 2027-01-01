#!/usr/bin/env python3
"""Regression tests for chronological RSSI history in /api/contact and drawDW."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz TEXT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.commit()
    conn.close()


def _extract_draw_dw_source():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    m = re.search(r"function drawDW\(\)\{.*?\nfunction closeDrawer\(\)", html, re.S)
    if not m:
        raise AssertionError("Could not locate function drawDW() in deck/index.html")
    return m.group(0).rsplit("\nfunction closeDrawer()", 1)[0]


class TestContactApiHistoryOrder(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_contact_hist_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "test-contact-hist-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_contact_api_returns_ascending_chronological_history(self):
        key = "w:aa:bb:cc:dd:ee:01"
        now = int(time.time())
        samples = [
            (now - 600, -90),
            (now - 400, -76),
            (now - 200, -63),
            (now - 10, -50),
        ]
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "APPROACH-AP", 6, "2437", -50, "WPA2", "Test", now - 600, now - 10),
        )
        # Insert out of order to ensure ORDER BY ts DESC LIMIT 720 + reverse() drives ordering
        for ts, v in [samples[2], samples[0], samples[3], samples[1]]:
            conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(ts), float(v)))
        conn.commit()
        conn.close()

        data = self._get_json(f"/api/contact?key={key}")
        hist = data["hist"]
        self.assertEqual(hist, [[ts, float(v)] for ts, v in samples])
        self.assertLess(hist[0][0], hist[-1][0])
        self.assertEqual(hist[0][1], -90.0)
        self.assertEqual(hist[-1][1], -50.0)

    def test_contact_api_more_than_720_samples_returns_newest_720_ascending(self):
        key = "w:11:22:33:44:55:66"
        total = 800
        base_ts = int(time.time()) - total * 5
        conn = sqlite3.connect(self.db_path)
        rows = [(key, float(base_ts + i * 5), float(-95 + (i % 50))) for i in range(total)]
        conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()

        data = self._get_json(f"/api/contact?key={key}")
        hist = data["hist"]
        self.assertEqual(len(hist), 720)

        expected = [[round(ts), v] for _, ts, v in rows[-720:]]
        self.assertEqual(hist, expected)
        # Strictly ascending timestamps, starting at index 80 (not index 0)
        timestamps = [pt[0] for pt in hist]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertEqual(timestamps[0], base_ts + 80 * 5)
        self.assertEqual(timestamps[-1], base_ts + (total - 1) * 5)

    def test_contact_api_empty_and_single_sample(self):
        empty_data = self._get_json("/api/contact?key=w:00:00:00:00:00:00")
        self.assertEqual(empty_data["hist"], [])

        key = "w:00:00:00:00:00:01"
        ts = int(time.time()) - 15
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(ts), -62.0))
        conn.commit()
        conn.close()

        single_data = self._get_json(f"/api/contact?key={key}")
        self.assertEqual(single_data["hist"], [[ts, -62.0]])

    def test_contact_api_filters_null_non_numeric_and_non_finite_rssi_rows(self):
        key = "w:aa:bb:cc:dd:ee:99"
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(now - 300), -88.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(now - 240), None))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, None, -70.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(now - 180), "bad"))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(now - 120), float("inf")))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(now - 90), -float("inf")))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float("inf"), -65.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, float(now - 60), -74.0))
        conn.commit()
        conn.close()

        data = self._get_json(f"/api/contact?key={key}")
        self.assertEqual(data["hist"], [[now - 300, -88.0], [now - 60, -74.0]])
        json.dumps(data, allow_nan=False)

    def test_contact_api_lte_lookup_facts_sib1_overlay_history_and_query_hists(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        # Two cell observations for PCI 248 (older without rssi, newer with rsrp/rssi)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (
                float(now - 600),
                "READY",
                json.dumps([{"pci": 248, "earfcn": 66786, "rsrp": -102, "ci": 111111, "tac": 100, "mcc": "310", "mnc": "260"}]),
            ),
        )
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (
                float(now - 120),
                "READY",
                json.dumps([{"pci": 248, "earfcn": 66786, "rsrp": -94, "rssi": -66}]),
            ),
        )
        # Older and newer sib1 rows on legacy schema (ts, pci, data) — newest must overlay
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (float(now - 500), 248, json.dumps({"cell_id": 222222, "tac": 200, "mcc": "310", "mnc": "260"})),
        )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (float(now - 60), 248, json.dumps({"cell_id": 44123456, "tac": 15432, "mcc": "310", "mnc": "410"})),
        )
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:248", float(now - 120), -94.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:248", float(now - 600), -102.0))
        conn.commit()
        conn.close()

        data = self._get_json("/api/contact?key=c:248")
        facts = data["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(facts["pci"], 248)
        self.assertEqual(facts["earfcn"], 66786)
        self.assertAlmostEqual(facts["mhz"], 2145.0)
        self.assertEqual(facts["rsrp"], -94)
        self.assertEqual(facts["rssi"], -66)
        self.assertEqual(facts["cell_id"], 44123456)
        self.assertEqual(facts["tac"], 15432)
        self.assertEqual(facts["mcc"], "310")
        self.assertEqual(facts["mnc"], "410")
        self.assertEqual(facts["first"], float(now - 600))
        self.assertEqual(facts["last"], float(now - 60))
        self.assertEqual(data["hist"], [[now - 600, -102.0], [now - 120, -94.0]])
        self.assertGreaterEqual(data["active_days_7d"], 1)

        # query_hists() must include c:248 for Time Machine replay
        conn = sqlite3.connect(self.db_path)
        try:
            hists = deck_server.query_hists(conn, mins=1440, now=now)
        finally:
            conn.close()
        self.assertIn("c:248", hists)
        self.assertEqual(hists["c:248"], [[now - 600, -102.0], [now - 300, -94.0]])

    def test_contact_api_lte_malformed_missing_and_simless_null_signal(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (float(now - 30), "ABSENT", json.dumps([{"pci": 12, "earfcn": 66786}])),
        )
        conn.commit()
        conn.close()

        for bad_key in ("c:?", "c:abc", "c:-1", "c:504", "c:999", "c:", "c:404"):
            res = self._get_json(f"/api/contact?key={bad_key}")
            self.assertIsNone(res["facts"], f"Expected facts=None for {bad_key}")

        simless = self._get_json("/api/contact?key=c:12")
        self.assertIsNotNone(simless["facts"])
        self.assertEqual(simless["facts"]["pci"], 12)
        self.assertEqual(simless["facts"]["earfcn"], 66786)
        self.assertAlmostEqual(simless["facts"]["mhz"], 2145.0)
        self.assertIsNone(simless["facts"]["rsrp"])
        self.assertIsNone(simless["facts"]["rssi"])
        self.assertEqual(simless["hist"], [])

    def test_contact_api_lte_bounded_cells_scan_and_rssi_hist_first_ts(self):
        now = int(time.time())
        old_ts = float(now - 90000)
        recent_base = float(now - 3000)
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)")
        # Row 0 (older than the 24-hour cells window): contains PCI 301 (only here) and PCI 302
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (
                old_ts,
                "READY",
                json.dumps([
                    {"pci": 301, "earfcn": 675, "rsrp": -105, "cell_id": 10001},
                    {"pci": 302, "earfcn": 675, "rsrp": -104, "cell_id": 20001},
                ]),
            ),
        )
        # Insert 505 newer rows within the 24-hour window: 504 filler rows + 1 recent row for PCI 302
        filler_rows = [
            (recent_base + (i + 1) * 5.0, "READY", json.dumps([{"pci": 99, "earfcn": 66786, "rsrp": -90}]))
            for i in range(504)
        ]
        conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", filler_rows)
        newest_ts = recent_base + 505 * 5.0
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (
                newest_ts,
                "READY",
                json.dumps([{"pci": 302, "earfcn": 66786, "rsrp": -88, "cell_id": 20002}]),
            ),
        )
        # Both PCIs have older rssi_hist entries at old_ts - 500
        hist_first = old_ts - 500.0
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:301", hist_first, -105.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:302", hist_first, -104.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:302", newest_ts, -88.0))
        conn.commit()
        conn.close()

        # PCI 301 is outside the 24-hour cells window and absent from sib1; rssi_hist alone must NOT create facts
        res_301 = self._get_json("/api/contact?key=c:301")
        self.assertIsNone(res_301["facts"])

        # PCI 302 is within the 24-hour cells window and preserves older first timestamp from rssi_hist
        res_302 = self._get_json("/api/contact?key=c:302")
        facts = res_302["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(facts["pci"], 302)
        self.assertEqual(facts["earfcn"], 66786)
        self.assertEqual(facts["cell_id"], 20002)
        self.assertEqual(facts["rsrp"], -88)
        self.assertEqual(facts["first"], hist_first)
        self.assertEqual(facts["last"], newest_ts)

    def test_contact_api_lte_stale_sib1_does_not_overwrite_newer_cells_identity(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        # Newer cells row at ts=now-100 with cell_id, tac, mcc, earfcn (mnc intentionally omitted)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (
                float(now - 100),
                "READY",
                json.dumps([
                    {
                        "pci": 150,
                        "earfcn": 66786,
                        "rsrp": -92,
                        "cell_id": 999001,
                        "tac": 5001,
                        "mcc": "310",
                    }
                ]),
            ),
        )
        # Stale same-band sib1 row at ts=now-1000: must NOT overwrite cell_id/tac/mcc, but SHOULD fill missing mnc
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (
                float(now - 1000),
                150,
                json.dumps(
                    {
                        "earfcn": 66786,
                        "cell_id": 111001,
                        "tac": 1001,
                        "mcc": "311",
                        "mnc": "410",
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()

        facts = self._get_json("/api/contact?key=c:150")["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(facts["earfcn"], 66786)
        self.assertAlmostEqual(facts["mhz"], 2145.0)
        self.assertEqual(facts["cell_id"], 999001)
        self.assertEqual(facts["tac"], 5001)
        self.assertEqual(facts["mcc"], "310")
        self.assertEqual(facts["mnc"], "410")
        self.assertEqual(facts["first"], float(now - 1000))
        self.assertEqual(facts["last"], float(now - 100))

    def test_contact_api_lte_more_than_20_sib1_rows_preserves_full_first_ts(self):
        now = int(time.time())
        base_ts = float(now - 5000)
        conn = sqlite3.connect(self.db_path)
        for i in range(25):
            conn.execute(
                "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
                (
                    base_ts + i * 10.0,
                    210,
                    json.dumps({"cell_id": 5000 + i, "tac": 300 + i, "mcc": "310", "mnc": "260"}),
                ),
            )
        conn.commit()
        conn.close()

        facts = self._get_json("/api/contact?key=c:210")["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(facts["cell_id"], 5024)
        self.assertEqual(facts["tac"], 324)
        self.assertEqual(facts["first"], base_ts)
        self.assertEqual(facts["last"], base_ts + 240.0)

    def test_contact_api_lte_string_earfcn_in_cells_and_sib1(self):
        # Unit-test _parse_lte_earfcn edge cases directly
        self.assertEqual(deck_server._parse_lte_earfcn(675), 675)
        self.assertEqual(deck_server._parse_lte_earfcn(0), 0)
        self.assertEqual(deck_server._parse_lte_earfcn("675"), 675)
        self.assertEqual(deck_server._parse_lte_earfcn(" 66786 "), 66786)
        for bad in (True, False, -1, 675.0, "", "   ", "-5", "abc", "675.0", "²", None):
            self.assertIsNone(deck_server._parse_lte_earfcn(bad), f"Expected None for {bad!r}")

        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        # Add earfcn column to sib1 (modern schema) to test string earfcn in both column and JSON
        conn.execute("ALTER TABLE sib1 ADD COLUMN earfcn TEXT")
        # PCI 320: string earfcn in cells payload
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (float(now - 60), "READY", json.dumps([{"pci": 320, "earfcn": " 675 ", "rsrp": -95}])),
        )
        # PCI 321: string earfcn in sib1.earfcn column (fills earfcn when cells omits it)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (float(now - 200), "READY", json.dumps([{"pci": 321, "rsrp": -98}])),
        )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (float(now - 50), 321, "66786", json.dumps({"cell_id": 77701, "tac": 701})),
        )
        # PCI 322: string earfcn in sib1.data JSON (with NULL sib1.earfcn column)
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (float(now - 40), 322, None, json.dumps({"earfcn": "675", "cell_id": 77702})),
        )
        conn.commit()
        conn.close()

        f320 = self._get_json("/api/contact?key=c:320")["facts"]
        self.assertEqual(f320["earfcn"], 675)
        self.assertAlmostEqual(f320["mhz"], 1937.5)

        f321 = self._get_json("/api/contact?key=c:321")["facts"]
        self.assertEqual(f321["earfcn"], 66786)
        self.assertAlmostEqual(f321["mhz"], 2145.0)
        self.assertEqual(f321["cell_id"], 77701)

        f322 = self._get_json("/api/contact?key=c:322")["facts"]
        self.assertEqual(f322["earfcn"], 675)
        self.assertAlmostEqual(f322["mhz"], 1937.5)

    def test_sib1_pci_ts_index_created_by_lte_decode_and_rfdb_fleet(self):
        import lte_decode  # noqa: E402
        import rfdb_fleet  # noqa: E402
        from unittest import mock

        # 1. lte_decode._flush_rfdb creates idx_sib1_pci_ts
        flush_db = os.path.join(self.tmpdir, "flush_idx.db")
        with mock.patch.object(lte_decode, "RFDB", flush_db):
            self.assertTrue(
                lte_decode._flush_rfdb(
                    sib1_rows=[(time.time(), 248, 66786, json.dumps({"cell_id": 1}), "tb-x704v")]
                )
            )
        conn = sqlite3.connect(flush_db)
        try:
            idx_names = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_sib1_pci_ts", idx_names)
            plan_bounds = " ".join(
                str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN SELECT MIN(ts), MAX(ts) FROM sib1 WHERE pci=?", (248,))
            )
            plan_recent = " ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts, earfcn, data FROM sib1 WHERE pci=? ORDER BY ts DESC LIMIT 20",
                    (248,),
                )
            )
            self.assertIn("idx_sib1_pci_ts", plan_bounds)
            self.assertIn("idx_sib1_pci_ts", plan_recent)
        finally:
            conn.close()

        # 2. rfdb_fleet.migrate_rfdb_node_provenance creates idx_sib1_pci_ts on legacy DB
        legacy_db = os.path.join(self.tmpdir, "legacy_idx.db")
        lconn = sqlite3.connect(legacy_db)
        try:
            lconn.execute("CREATE TABLE sib1 (ts REAL, pci INT, data TEXT)")
            lconn.commit()
            rfdb_fleet.migrate_rfdb_node_provenance(lconn, default_node_id="tb-x704v")
            idx_names = {
                r[0] for r in lconn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_sib1_pci_ts", idx_names)
        finally:
            lconn.close()


class TestLteRssiHistWriters(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_hist_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_rf_collector_lte_poll_writes_measured_and_skips_null_or_invalid(self):
        import rf_collector  # noqa: E402
        from unittest import mock

        # Use legacy schema without node_id to verify backwards compatibility
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL)")
        conn.commit()

        lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        now = time.time()
        with open(lte_state_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "status": "DIAG_SIB_LIVE",
                    "state": "DIAG_SIB_LIVE",
                    "diag_decode_ts": now,
                    "cells": [
                        {"pci": 248, "earfcn": 66786, "rsrp": -95},
                        {"pci": 101, "earfcn": 66786, "rsrp": None, "rssi": -72},
                        {"pci": 102, "earfcn": 66786, "rsrp": None, "rssi": None},
                        {"pci": 103, "earfcn": 66786},
                        {"pci": 104, "earfcn": 66786, "rsrp": 2147483647},
                        {"pci": 999, "earfcn": 66786, "rsrp": -85},
                    ],
                },
                fh,
            )

        orig_hist_t = dict(rf_collector.HIST_T)
        rf_collector.HIST_T.clear()
        st = {}
        try:
            with mock.patch.object(rf_collector, "LTE_STATE", lte_state_path), \
                 mock.patch.object(rf_collector.trusted_io, "read_rf_state", return_value=("ABSENT", [])):
                rf_collector.lte_poll(conn, st)
        finally:
            rf_collector.HIST_T.clear()
            rf_collector.HIST_T.update(orig_hist_t)

        rows = conn.execute("SELECT key, v FROM rssi_hist ORDER BY key").fetchall()
        conn.close()
        self.assertEqual(rows, [("c:101", -72.0), ("c:248", -95.0)])

    def test_scout_ingest_db_insert_cells_writes_measured_and_skips_null(self):
        import scout_ingest  # noqa: E402

        now = time.time()
        cells = [
            {"pci": 281, "earfcn": 66786, "rsrp": -95, "rssi": -65},
            {"pci": 104, "earfcn": 66786, "rsrp": -108, "rssi": None},
            {"pci": 55, "earfcn": 66786, "rsrp": None, "rssi": None},
            {"pci": 56, "earfcn": 66786, "rsrp": -150, "rssi": -10},
        ]
        ok = scout_ingest.db_insert_cells(now, "READY", cells, db_path=self.db_path)
        self.assertTrue(ok)

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT key, v FROM rssi_hist ORDER BY key").fetchall()
        conn.close()
        self.assertEqual(rows, [("c:104", -108.0), ("c:281", -95.0)])

        # Legacy schema without node_id on cells/rssi_hist
        legacy_db = os.path.join(self.tmpdir, "legacy.db")
        lconn = sqlite3.connect(legacy_db)
        lconn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
        lconn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL)")
        lconn.commit()
        lconn.close()

        self.assertTrue(
            scout_ingest.db_insert_cells(
                now, "READY", [{"pci": 7, "earfcn": 1950, "rssi": -78}], db_path=legacy_db
            )
        )
        lconn = sqlite3.connect(legacy_db)
        lrows = lconn.execute("SELECT key, v FROM rssi_hist").fetchall()
        lconn.close()
        self.assertEqual(lrows, [("c:7", -78.0)])

    def test_lte_decode_flush_rfdb_writes_measured_and_skips_null(self):
        import lte_decode  # noqa: E402
        from unittest import mock

        now = time.time()
        cells_payload = json.dumps(
            [
                {"pci": 248, "earfcn": 66786, "rsrp": -91},
                {"pci": 249, "earfcn": 66786, "rsrp": None, "rssi": None},
            ]
        )
        with mock.patch.object(lte_decode, "RFDB", self.db_path):
            flushed = lte_decode._flush_rfdb(
                cells_rows=[(now, "READY", cells_payload, "tb-x704v")]
            )
        self.assertTrue(flushed)

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT key, v, node_id FROM rssi_hist").fetchall()
        conn.close()
        self.assertEqual(rows, [("c:248", -91.0, "tb-x704v")])

        # SIM-less cells without rsrp/rssi must not create rssi_hist rows
        simless_db = os.path.join(self.tmpdir, "simless.db")
        with mock.patch.object(lte_decode, "RFDB", simless_db):
            flushed2 = lte_decode._flush_rfdb(
                cells_rows=[(now, "ABSENT", json.dumps([{"pci": 15, "earfcn": 66786}]), "tb-x704v")]
            )
        self.assertTrue(flushed2)
        sconn = sqlite3.connect(simless_db)
        has_hist = sconn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rssi_hist'"
        ).fetchone()
        sconn.close()
        self.assertIsNone(has_hist)


class TestDrawDWOrderingAndES5(unittest.TestCase):
    def test_draw_dw_uses_es5_copy_and_sort(self):
        src = _extract_draw_dw_source()
        self.assertIn("Array.isArray(DW.hist)", src)
        self.assertIn("pts.sort(function(a,b){return a[0]-b[0];})", src)
        self.assertNotIn("=>", src)
        self.assertNotRegex(src, r"\b(let|const)\b")
        self.assertNotIn("...", src)
        self.assertNotIn("Number.isFinite", src)

    def test_draw_dw_sorts_unsorted_points_and_labels_latest_sample(self):
        src = _extract_draw_dw_source()
        harness = r"""
const drawDWSource = %s;
let DW = null;
const ops = [];
const mockCtx = {
  fillStyle: "",
  strokeStyle: "",
  font: "",
  fillRect: function(){},
  strokeRect: function(){},
  beginPath: function(){ ops.push(["beginPath"]); },
  moveTo: function(x, y){ ops.push(["moveTo", x, y]); },
  lineTo: function(x, y){ ops.push(["lineTo", x, y]); },
  stroke: function(){ ops.push(["stroke"]); },
  fillText: function(txt, x, y){ ops.push(["fillText", txt, x, y, this.fillStyle]); }
};
const mockCanvas = { getContext: function(){ return mockCtx; } };
function $(id){ return id === "dwC" ? mockCanvas : null; }
const NOW_S = 1700001000;
function ago(ts){ return Math.max(0, Math.round(NOW_S - ts)) + "s"; }

eval(drawDWSource);

// 1. Descending / unsorted approaching emitter (-90 oldest -> -50 newest)
const original = [
  [NOW_S - 10, -50],
  [NOW_S - 600, -90],
  [NOW_S - 300, -70]
];
const snapshot = JSON.parse(JSON.stringify(original));
DW = { hist: original };
ops.length = 0;
drawDW();
const plotOps = ops.slice();
const mutated = JSON.stringify(DW.hist) !== JSON.stringify(snapshot);

// 2. Empty history
DW = { hist: [] };
ops.length = 0;
drawDW();
const emptyOps = ops.slice();

// 3. Single-sample history
DW = { hist: [[NOW_S - 5, -65]] };
ops.length = 0;
drawDW();
const singleOps = ops.slice();

// 4. Malformed / null rows mixed with unsorted valid samples
const withNulls = [
  null,
  [NOW_S - 10, -115],
  undefined,
  { bad: true },
  [null, -120],
  [NOW_S - 300, -132],
  [NOW_S - 150, -124]
];
const withNullsSnapshot = withNulls.map(function(r){ return r === undefined ? "__undef__" : r; });
DW = { hist: withNulls };
ops.length = 0;
drawDW();
const nullMixedOps = ops.slice();
const nullMixedMutated = JSON.stringify(withNulls.map(function(r){ return r === undefined ? "__undef__" : r; })) !== JSON.stringify(withNullsSnapshot);

// 5. All-null rows history -> collecting placeholder without throwing
DW = { hist: [null, null, [NaN, -80]] };
ops.length = 0;
drawDW();
const allNullOps = ops.slice();

console.log(JSON.stringify({ plotOps, mutated, emptyOps, singleOps, nullMixedOps, nullMixedMutated, allNullOps }));
""" % json.dumps(src)

        proc = subprocess.run(
            ["node", "-e", harness],
            capture_output=True,
            text=True,
            check=True,
        )
        res = json.loads(proc.stdout)

        # DW.hist must not be mutated in-place
        self.assertFalse(res["mutated"], "drawDW must sort a copy without mutating DW.hist")
        self.assertFalse(res["nullMixedMutated"], "drawDW must not mutate DW.hist when filtering null rows")

        # Line path must go from oldest (-90 dBm -> lower on canvas = larger y) to newest (-50 dBm -> higher on canvas = smaller y)
        path_pts = [op for op in res["plotOps"] if op[0] in ("moveTo", "lineTo")]
        self.assertEqual(len(path_pts), 3)
        self.assertEqual(path_pts[0][0], "moveTo")
        self.assertAlmostEqual(path_pts[0][1], 20.0)
        self.assertAlmostEqual(path_pts[-1][1], 840.0)
        # py(oldest -90) > py(mid -70) > py(newest -50) => upward slope on canvas
        self.assertGreater(path_pts[0][2], path_pts[1][2])
        self.assertGreater(path_pts[1][2], path_pts[2][2])

        # Cyan top-right label must display the latest sample (-50 dBm 10s ago), not -90 dBm 600s ago
        cyan_labels = [op for op in res["plotOps"] if op[0] == "fillText" and op[4] == "#00FFCC"]
        self.assertEqual(len(cyan_labels), 1)
        self.assertEqual(cyan_labels[0][1], "-50 dBm 10s ago")

        # Mixed null/malformed rows with LTE RSRP samples must sort cleanly and expand Y-axis to -140..-30 dBm
        mixed_pts = [op for op in res["nullMixedOps"] if op[0] in ("moveTo", "lineTo")]
        self.assertEqual(len(mixed_pts), 3)
        self.assertGreater(mixed_pts[0][2], mixed_pts[1][2])
        self.assertGreater(mixed_pts[1][2], mixed_pts[2][2])
        self.assertLess(mixed_pts[0][2], 140.0)
        mixed_texts = [op[1] for op in res["nullMixedOps"] if op[0] == "fillText"]
        self.assertIn("-140 dBm", mixed_texts)
        self.assertIn("-85 dBm", mixed_texts)
        self.assertIn("-30 dBm", mixed_texts)

        # Empty, single-sample, and all-null histories must render the collecting placeholder
        for label, case_ops in (
            ("empty", res["emptyOps"]),
            ("single", res["singleOps"]),
            ("all_null", res["allNullOps"]),
        ):
            texts = [op[1] for op in case_ops if op[0] == "fillText"]
            self.assertIn("NO HISTORY YET - COLLECTING", texts, f"{label} history should show placeholder")


if __name__ == "__main__":
    unittest.main()
