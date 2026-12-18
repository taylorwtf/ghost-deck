#!/usr/bin/env python3
"""Unit and HTTP integration tests for RFC-4180 CSV/GeoJSON exports and authenticated UI downloads."""

import csv
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


ALL_EXPORT_TABLES = ("wifi", "cells", "events", "gnss", "phy", "mib", "paging", "sib1")


def _init_export_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE paging (ts REAL, data TEXT)")
    conn.execute("CREATE TABLE sib1 (ts REAL, pci INT, data TEXT)")

    conn.execute(
        "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("aa:bb:cc:dd:ee:ff", 'Cafe, "Free"\nWiFi', 6, 2437, -58, "WPA2", None, 1700000000.0, 1700000100.0),
    )
    cell_json = json.dumps([{"earfcn": 5110, "pci": 142, "rsrp": -95, "note": 'line1\n"quoted"'}])
    conn.execute("INSERT INTO cells VALUES (?, ?, ?)", (1700000001.0, None, cell_json))

    event_json = json.dumps({"earfcn": 5110, "pci": 142, "msg": 'alert, "high"\npriority'})
    conn.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (1700000002.0, "lte_decode", "NEW_CELL", event_json))

    conn.execute("INSERT INTO gnss VALUES (?, ?, ?, ?, ?, ?)", (1700000003.0, 37.7749, -122.4194, 15.2, 8, 34.5))
    conn.execute("INSERT INTO phy VALUES (?, ?)", (1700000004.0, -78.5))
    conn.execute("INSERT INTO mib VALUES (?, ?)", (1700000005.0, json.dumps({"dl_bw": 50, "phich": "normal"})))
    conn.execute("INSERT INTO paging VALUES (?, ?)", (1700000006.0, json.dumps({"records": 2, "imsi": None})))
    conn.execute("INSERT INTO sib1 VALUES (?, ?, ?)", (1700000007.0, 142, json.dumps({"mcc": "310", "mnc": "410", "tac": 12345})))

    conn.commit()
    conn.close()


class TestExports(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_export_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_export_db(self.db_path)

        self.export_dir = os.path.join(self.tmpdir, "export")
        self.bundle_dir = os.path.join(self.export_dir, "20261217_0000")
        os.makedirs(self.bundle_dir, exist_ok=True)
        with open(os.path.join(self.bundle_dir, "events.csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["ts", "src", "kind", "data"])
            w.writerow([1700000002.0, "lte_decode", "NEW_CELL", json.dumps({"earfcn": 5110, "pci": 142})])
        with open(os.path.join(self.bundle_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"events": [1, "0123456789abcdef0123456789abcdef"]}, fh)

        self.token = "export-test-token-0123456789abcdef012345"

        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_db = deck_server.s2_db

        deck_server.RFDB = self.db_path
        deck_server.EXPORT_DIR = self.export_dir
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
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.s2_db = self._orig_s2_db

    def _get(self, path, headers=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def test_csv_export_preserves_embedded_json_and_none(self):
        raw_events = deck_server.csv_export("events")
        rows = list(csv.reader(io.StringIO(raw_events)))
        self.assertEqual(rows[0], ["ts", "src", "kind", "data"])
        self.assertEqual(len(rows), 2)
        parsed = json.loads(rows[1][3])
        self.assertEqual(parsed, {"earfcn": 5110, "pci": 142, "msg": 'alert, "high"\npriority'})

        raw_cells = deck_server.csv_export("cells")
        cell_rows = list(csv.reader(io.StringIO(raw_cells)))
        self.assertEqual(cell_rows[0], ["ts", "sim", "data"])
        self.assertEqual(cell_rows[1][1], "")  # None formatted cleanly as empty string
        parsed_cells = json.loads(cell_rows[1][2])
        self.assertEqual(parsed_cells, [{"earfcn": 5110, "pci": 142, "rsrp": -95, "note": 'line1\n"quoted"'}])

        raw_wifi = deck_server.csv_export("wifi")
        wifi_rows = list(csv.reader(io.StringIO(raw_wifi)))
        self.assertEqual(wifi_rows[1][1], 'Cafe, "Free"\nWiFi')
        self.assertEqual(wifi_rows[1][6], "")  # vendor=None -> ""

    def test_csv_export_rejects_non_allowlisted_table(self):
        with self.assertRaises(ValueError):
            deck_server.csv_export("sqlite_master")
        with self.assertRaises(ValueError):
            deck_server.csv_export("cells; DROP TABLE cells; --")

    def test_all_direct_export_routes_return_200_with_headers(self):
        for table in ALL_EXPORT_TABLES:
            status, body, headers = self._get(f"/api/export/{table}")
            self.assertEqual(status, 200, f"expected 200 for {table}")
            self.assertEqual(headers.get("Content-Type"), "text/csv; charset=utf-8")
            self.assertEqual(
                headers.get("Content-Disposition"),
                f'attachment; filename="{table}.csv"',
            )
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
            rows = list(csv.reader(io.StringIO(body.decode("utf-8"))))
            self.assertGreaterEqual(len(rows), 2, f"expected header + row for {table}")

        status, body, headers = self._get("/api/export/geojson")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/geo+json; charset=utf-8")
        self.assertEqual(headers.get("Content-Disposition"), 'attachment; filename="gnss.geojson"')
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        gj = json.loads(body.decode("utf-8"))
        self.assertEqual(gj["type"], "FeatureCollection")
        self.assertEqual(len(gj["features"]), 1)
        self.assertEqual(gj["features"][0]["geometry"]["coordinates"], [-122.4194, 37.7749])

    def test_db_error_returns_500_json_not_csv_comment(self):
        def broken_db():
            raise sqlite3.OperationalError("database is locked")

        deck_server.s2_db = broken_db

        status, body, headers = self._get("/api/export/cells")
        self.assertEqual(status, 500)
        self.assertTrue((headers.get("Content-Type") or "").startswith("application/json"))
        self.assertFalse(body.startswith(b"#"))
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload.get("ok"))
        self.assertIn("database is locked", payload.get("err", ""))

        status, body, headers = self._get("/api/export/geojson")
        self.assertEqual(status, 500)
        self.assertTrue((headers.get("Content-Type") or "").startswith("application/json"))
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload.get("ok"))
        self.assertIn("database is locked", payload.get("err", ""))

    def test_unknown_and_nested_export_routes_return_404(self):
        for bad_path in ("/api/export/unknown", "/api/export/foo/cells", "/api/export/sqlite_master"):
            status, body, headers = self._get(bad_path)
            self.assertEqual(status, 404, f"expected 404 for {bad_path}")

    def test_exportfile_returns_attachment_header_and_security_headers(self):
        status, body, headers = self._get("/api/exportfile?dir=20261217_0000&table=events")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/csv; charset=utf-8")
        self.assertEqual(
            headers.get("Content-Disposition"),
            'attachment; filename="20261217_0000_events.csv"',
        )
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        rows = list(csv.reader(io.StringIO(body.decode("utf-8"))))
        self.assertEqual(json.loads(rows[1][3]), {"earfcn": 5110, "pci": 142})

    def test_index_html_has_direct_exports_and_no_deck_token_in_export_links(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        for kind in (*ALL_EXPORT_TABLES, "geojson"):
            self.assertIn(f'data-export-kind="{kind}"', html_src)
        self.assertNotIn("&deck_token=", html_src)
        self.assertIsNone(re.search(r'href\s*=\s*["\'][^"\']*exportfile[^"\']*deck_token', html_src))


if __name__ == "__main__":
    unittest.main()
