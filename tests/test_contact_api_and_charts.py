#!/usr/bin/env python3
"""Regression tests for /api/contact RSSI history ordering and contact drawer / Signal Lab charts."""

import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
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
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.commit()
    conn.close()


class TestContactApiOrdering(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_contact_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "test-contact-token-0123456789abcdef"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECK_TOKEN_FILE = self.token_file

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

    def _get_contact(self, key):
        url = f"{self.base_url}/api/contact?key={urllib.parse.quote(key, safe='')}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_contact_api_returns_720_newest_in_ascending_order(self):
        bssid = "aa:bb:cc:dd:ee:ff"
        key = f"w:{bssid}"
        now = int(time.time())
        base_ts = now - 800 * 60

        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (bssid, "GhostNet", 6, 2437, -52, "WPA2", "Acme", base_ts, now),
        )
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", (key, "known node"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", (key, now))
        # Insert 800 rows; contact_api should return the 720 newest in ascending timestamp order.
        rows = [(key, base_ts + i * 60, -90 + (i % 40)) for i in range(800)]
        conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()

        data = self._get_contact(key)
        hist = data["hist"]
        self.assertEqual(len(hist), 720)

        expected_first_ts = base_ts + 80 * 60
        expected_last_ts = base_ts + 799 * 60
        self.assertEqual(hist[0][0], expected_first_ts)
        self.assertEqual(hist[-1][0], expected_last_ts)

        timestamps = [pt[0] for pt in hist]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertLess(timestamps[0], timestamps[-1])

        # Verify other contact fields remain intact.
        self.assertEqual(data["key"], key)
        self.assertEqual(data["facts"]["ssid"], "GhostNet")
        self.assertEqual(data["note"], "known node")
        self.assertTrue(data["watch"])
        self.assertGreaterEqual(data["active_days_7d"], 1)

    def test_contact_api_handles_zero_and_one_samples(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("w:11:22:33:44:55:66", now, -65))
        conn.commit()
        conn.close()

        empty = self._get_contact("w:00:00:00:00:00:00")
        self.assertEqual(empty["hist"], [])

        single = self._get_contact("w:11:22:33:44:55:66")
        self.assertEqual(len(single["hist"]), 1)
        self.assertEqual(single["hist"][0], [now, -65])


class TestIndexHtmlCharts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def _extract_fn(self, name):
        m = re.search(rf"function {re.escape(name)}\([^)]*\)\{{.*?\n\}}", self.html, re.DOTALL)
        self.assertIsNotNone(m, f"Function {name} not found in deck/index.html")
        return m.group(0)

    def test_drawDW_draws_connected_segments_in_es5(self):
        fn = self._extract_fn("drawDW")
        self.assertNotIn("p0?x.lineTo", fn)
        self.assertIn("if(i===0)x.moveTo(px,py);else x.lineTo(px,py);", fn)
        self.assertIn("pts[pts.length-1]", fn)
        # Ensure ES5-only syntax in drawDW
        self.assertNotRegex(fn, r"\b(let|const)\b|=>")

    def test_drawSigLab_preserves_selection_escapes_options_and_fetches_full_history(self):
        fn = self._extract_fn("drawSigLab")
        chart_fn = self._extract_fn("renderSigLabChart")

        # Placeholder-aware stale check
        self.assertIn("sel.options.length!==ks.length+1", fn)
        # Safe DOM option construction instead of string interpolation
        self.assertIn('document.createElement("option")', fn)
        self.assertIn("opt.value=ks[i]", fn)
        self.assertIn("opt.textContent=lb", fn)
        self.assertNotIn("sel.innerHTML=", fn)
        self.assertNotIn('<option value="\'+ks[i]', fn)
        # Restore previous selection before defaulting to index 1
        self.assertIn("if(k0&&hists[k0])sel.value=k0;", fn)
        # Fetch full history from /api/contact with stale-response guard and HISTS fallback
        self.assertIn('fetch("/api/contact?key="+encodeURIComponent(k))', fn)
        self.assertIn("sel.value!==k", fn)
        self.assertIn("d.hist", fn)
        self.assertIn("window.HISTS", fn)
        # Ensure ES5-only syntax in drawSigLab and renderSigLabChart
        self.assertNotRegex(fn, r"\b(let|const)\b|=>")
        self.assertNotRegex(chart_fn, r"\b(let|const)\b|=>")


if __name__ == "__main__":
    unittest.main()
