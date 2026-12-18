#!/usr/bin/env python3
"""Unit and API tests for 24h insights_bundle hourly buckets and PRES ES5 state."""

import json
import os
import re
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


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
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


class TestPresRhythmAndState(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pres_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-pres-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.DECK_TOKEN_FILE = self.token_file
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
        deck_server.DECK_TOKEN_FILE = self._orig_token_file

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_insights_bundle_includes_24h_hourly_counts(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "Beacon24", 6, 2437, -42, "WPA2", "Test", now - 86000, now - 10),
        )
        # Seed 24 hourly buckets: hour ago h gets (h % 3) + 1 samples
        expected = [0] * 24
        for age_h in range(24):
            count = (age_h % 3) + 1
            idx = 23 - age_h
            expected[idx] = count
            for s in range(count):
                ts = now - age_h * 3600 - 120 - s * 10
                conn.execute(
                    "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                    ("w:aa:bb:cc:dd:ee:01", ts, -50 - age_h),
                )
        # Insert an out-of-window (>24h) row that must be excluded
        conn.execute(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:01", now - 90000, -90),
        )
        conn.commit()
        conn.close()

        ins = self._get_json("/api/insights")
        self.assertIn("contacts", ins)
        contact = ins["contacts"].get("w:aa:bb:cc:dd:ee:01")
        self.assertIsNotNone(contact)
        self.assertEqual(contact["label"], "Beacon24")
        self.assertIn("hours", contact)
        self.assertEqual(len(contact["hours"]), 24)
        self.assertEqual(contact["hours"], expected)
        self.assertEqual(contact["n"], sum(expected))

    def test_hists_api_keeps_40m_default(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        # Recent point (5m ago) and older point (3h ago)
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("w:11:22:33:44:55:66", now - 300, -55))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("w:11:22:33:44:55:66", now - 3 * 3600, -65))
        conn.commit()
        conn.close()

        hists = self._get_json("/api/hists")
        pts = hists.get("w:11:22:33:44:55:66", [])
        self.assertEqual(len(pts), 1)
        self.assertEqual(pts[0][1], -55)

    def test_index_html_es5_and_no_duplicate_pres_decl(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn("var PRES=null", html)
        self.assertIn('if(VIEW==="pres"){loadPres();drawPresLedger();}', html)
        self.assertIn("b[1].close-a[1].close", html)
        self.assertIn("presence_1h \"+(PRES||0)", html)
        self.assertIsNone(re.search(r"\bM\.watch\b", html))

        # Verify modified functions use strictly ES5 syntax
        for fn_name in ("fetchINS", "loadPres", "openReport"):
            start = html.find(f"function {fn_name}(")
            self.assertNotEqual(start, -1, f"Could not find function {fn_name}")
            brace_open = html.find("{", start)
            depth = 0
            end = brace_open
            for idx in range(brace_open, len(html)):
                ch = html[idx]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = idx + 1
                        break
            body = html[start:end]
            self.assertGreater(len(body), 20, f"Empty body for {fn_name}")
            self.assertNotRegex(body, r"\b(let|const)\b", f"ES6 declaration in {fn_name}")
            self.assertNotIn("=>", body, f"Arrow function in {fn_name}")
            self.assertNotIn("`", body, f"Template literal in {fn_name}")


if __name__ == "__main__":
    unittest.main()
