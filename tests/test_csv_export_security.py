#!/usr/bin/env python3
"""Regression tests for RFC 4180 CSV quoting, formula-injection neutralization, and table allowlisting."""

import csv
import io
import json
import os
import shutil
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


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT)")
    conn.commit()
    conn.close()


class TestCsvSafeCell(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(deck_server._csv_safe_cell(None), "")
        self.assertEqual(deck_server._csv_safe_cell(""), "")

    def test_numeric_values_not_prefixed(self):
        self.assertEqual(deck_server._csv_safe_cell(-55), "-55")
        self.assertEqual(deck_server._csv_safe_cell(-122.4194), "-122.4194")
        self.assertEqual(deck_server._csv_safe_cell(0), "0")
        self.assertEqual(deck_server._csv_safe_cell(37.7749), "37.7749")

    def test_formula_prefixes_neutralized(self):
        for payload in (
            "=1+1",
            "+1",
            "-1",
            "@SUM(1,1)",
            "\t=1+1",
            "\tcmd",
            "\r=1+1",
            "\rcmd",
            "  =1+1",
            " \t+1",
            " \n-1",
            "   @SUM(1,1)",
        ):
            out = deck_server._csv_safe_cell(payload)
            self.assertEqual(out, "'" + payload, f"Expected leading quote for {payload!r}, got {out!r}")

    def test_normal_and_special_csv_strings_unchanged(self):
        for safe in ("HomeWiFi", "line1\nline2", 'quoted "ssid"', "a,b,c", "12345"):
            self.assertEqual(deck_server._csv_safe_cell(safe), safe)

    def test_bytes_values_neutralized(self):
        self.assertEqual(deck_server._csv_safe_cell(b"=1+1"), "'=1+1")
        self.assertEqual(deck_server._csv_safe_cell(b"ok"), "ok")


class TestCsvExportSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_csv_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.export_dir = os.path.join(self.tmpdir, "export")
        _init_test_db(self.db_path)

        self.token = "csv-export-test-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_token = deck_server.AUTH_TOKEN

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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), dict(e.headers)

    def test_proof_check_wifi_export(self):
        """Exact verification check from the task spec."""
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                ("aa:bb:cc:dd:ee:01", "=1+1", 6, 2437, -55, "WPA2", "VendorA", 100.0, 200.0),
                ("aa:bb:cc:dd:ee:02", "line1\nline2", 11, 2462, -62, "WPA2", "VendorB", 100.0, 200.0),
                ("aa:bb:cc:dd:ee:03", 'quoted "ssid"', 1, 2412, -70, "OPEN", "VendorC", 100.0, 200.0),
            ],
        )
        conn.commit()
        conn.close()

        status, body, headers = self._get("/api/export/wifi")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Content-Type", "").startswith("text/csv"))

        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(rows), 4)  # header + 3 rows; newline must not split rows
        by_bssid = {r[0]: r for r in rows[1:]}
        self.assertFalse(by_bssid["aa:bb:cc:dd:ee:01"][1].startswith("="))
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"][1], "'=1+1")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"][1], "line1\nline2")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:03"][1], 'quoted "ssid"')
        # Negative numeric RSSI remains unprefixed numeric string
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"][4], "-55")

    def test_wifi_export_all_formula_prefixes_and_special_chars(self):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                ("11:11:11:11:11:01", "=1+1", 1, 2412, -45, "WPA2", "=VENDOR", 1.0, 2.0),
                ("11:11:11:11:11:02", "+1", 2, 2417, -50, "WPA2", None, 1.0, 2.0),
                ("11:11:11:11:11:03", "-1", 3, 2422, -55, "WPA2", "Acme, Inc.", 1.0, 2.0),
                ("11:11:11:11:11:04", "@SUM(1,1)", 4, 2427, -60, "WPA2", "Normal", 1.0, 2.0),
                ("11:11:11:11:11:05", "  =2+2", 5, 2432, -65, "WPA2", "\tVendor", 1.0, 2.0),
                ("11:11:11:11:11:06", "\r=3+3", 6, 2437, -70, "WPA2", "line1\nline2", 1.0, 2.0),
            ],
        )
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/export/wifi")
        self.assertEqual(status, 200)
        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(rows), 7)
        by_bssid = {r[0]: r for r in rows[1:]}

        self.assertEqual(by_bssid["11:11:11:11:11:01"][1], "'=1+1")
        self.assertEqual(by_bssid["11:11:11:11:11:01"][6], "'=VENDOR")
        self.assertEqual(by_bssid["11:11:11:11:11:02"][1], "'+1")
        self.assertEqual(by_bssid["11:11:11:11:11:02"][6], "")
        self.assertEqual(by_bssid["11:11:11:11:11:03"][1], "'-1")
        self.assertEqual(by_bssid["11:11:11:11:11:03"][6], "Acme, Inc.")
        self.assertEqual(by_bssid["11:11:11:11:11:04"][1], "'@SUM(1,1)")
        self.assertEqual(by_bssid["11:11:11:11:11:05"][1], "'  =2+2")
        self.assertEqual(by_bssid["11:11:11:11:11:05"][6], "'\tVendor")
        self.assertEqual(by_bssid["11:11:11:11:11:06"][1], "'\r=3+3")
        self.assertEqual(by_bssid["11:11:11:11:11:06"][6], "line1\nline2")
        # Numeric negative RSSI values stay parseable numbers
        self.assertEqual(by_bssid["11:11:11:11:11:03"][4], "-55")

    def test_gnss_negative_coordinates_stay_numeric_and_geojson_unaffected(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO gnss VALUES(?,?,?,?,?,?)", (1700000000.0, -33.8688, -122.4194, 15.5, 8, 34.2))
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/export/gnss")
        self.assertEqual(status, 200)
        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], "-33.8688")
        self.assertEqual(rows[1][2], "-122.4194")

        g_status, g_body, _ = self._get("/api/export/geojson")
        self.assertEqual(g_status, 200)
        geo = json.loads(g_body)
        self.assertEqual(geo["type"], "FeatureCollection")
        self.assertEqual(geo["features"][0]["geometry"]["coordinates"], [-122.4194, -33.8688])

    def test_table_allowlist_enforced_inside_csv_export(self):
        for bad_table in ("sqlite_master", "watch", "notes", "wifi; DROP TABLE wifi--", ""):
            with self.assertRaises(ValueError):
                deck_server.csv_export(bad_table)

        status, _, _ = self._get("/api/export/sqlite_master")
        self.assertEqual(status, 404)

    def test_do_action_export_and_exportfile_neutralize_formulas(self):
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                ("aa:bb:cc:dd:ee:01", "=1+1", 6, 2437, -55, "WPA2", "VendorA", 100.0, 200.0),
                ("aa:bb:cc:dd:ee:02", "+1", 11, 2462, -62, "WPA2", "VendorB", 100.0, 200.0),
                ("aa:bb:cc:dd:ee:03", "-1", 1, 2412, -70, "OPEN", "VendorC", 100.0, 200.0),
                ("aa:bb:cc:dd:ee:04", "@SUM(1,1)", 6, 2437, -48, "WPA2", "VendorD", 100.0, 200.0),
                ("aa:bb:cc:dd:ee:05", "line1\nline2", 6, 2437, -49, "WPA2", 'quoted "v"', 100.0, 200.0),
            ],
        )
        conn.commit()
        conn.close()

        res = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(res["ok"], res)
        dir_name = os.path.basename(res["dir"])
        self.assertTrue(os.path.isfile(os.path.join(res["dir"], "manifest.json")))

        status, body, headers = self._get(f"/api/exportfile?dir={dir_name}&table=wifi")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Content-Type", "").startswith("text/csv"))

        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(rows), 6)
        by_bssid = {r[0]: r for r in rows[1:]}
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"][1], "'=1+1")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:02"][1], "'+1")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:03"][1], "'-1")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:04"][1], "'@SUM(1,1)")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:05"][1], "line1\nline2")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:05"][6], 'quoted "v"')
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"][4], "-55")

    def test_csv_export_closes_sqlite_connection_on_success_and_error(self):
        closed = []

        class TrackingConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def close(self):
                closed.append(True)
                return self._inner.close()

        orig_s2_db = deck_server.s2_db
        try:
            deck_server.s2_db = lambda: TrackingConn(orig_s2_db())
            out = deck_server.csv_export("wifi")
            self.assertIn("bssid", out)
            self.assertEqual(len(closed), 1)

            # Drop wifi table to force a query error and confirm connection still closes
            conn = sqlite3.connect(self.db_path)
            conn.execute("DROP TABLE wifi")
            conn.commit()
            conn.close()

            err_out = deck_server.csv_export("wifi")
            self.assertTrue(err_out.startswith("# export unavailable:"))
            self.assertEqual(len(closed), 2)
        finally:
            deck_server.s2_db = orig_s2_db


if __name__ == "__main__":
    unittest.main()
