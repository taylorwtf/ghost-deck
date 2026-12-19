#!/usr/bin/env python3
"""Regression tests for oscilloscope, LTE truth, and FX chart projections."""

import datetime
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


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.commit()
    conn.close()


class TestChartProjections(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_charts_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "chart-test-token-0123456789abcdef"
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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_lte_truth_includes_server_ts_empty_and_populated(self):
        before = time.time()
        empty_payload = self._get_json("/api/lte_truth")
        after = time.time()
        self.assertIn("ts", empty_payload)
        self.assertIsInstance(empty_payload["ts"], (int, float))
        self.assertGreaterEqual(empty_payload["ts"], before - 1.0)
        self.assertLessEqual(empty_payload["ts"], after + 1.0)
        self.assertEqual(empty_payload["cells"], [])

        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 7200, "ABSENT", json.dumps([{"pci": 101, "earfcn": 5230}])),
        )
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 3600, "ABSENT", json.dumps([{"pci": 101, "earfcn": 5230}])),
        )
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 1800, "ABSENT", json.dumps([{"pci": 202, "earfcn": 1950}])),
        )
        conn.commit()
        conn.close()

        payload = self._get_json("/api/lte_truth")
        self.assertIn("ts", payload)
        self.assertGreaterEqual(payload["ts"], now)
        self.assertEqual(len(payload["cells"]), 2)
        by_pci = {c["pci"]: c for c in payload["cells"]}
        self.assertEqual(by_pci[101]["n"], 2)
        self.assertAlmostEqual(by_pci[101]["first"], now - 7200, delta=1.0)
        self.assertAlmostEqual(by_pci[101]["last"], now - 3600, delta=1.0)
        self.assertEqual(by_pci[202]["n"], 1)
        self.assertAlmostEqual(by_pci[202]["first"], by_pci[202]["last"], delta=0.01)

    def test_heat_presence7d_aggregates_7x24_sqlite_buckets(self):
        # Empty DB returns a zeroed 7x24 grid with zero mock data.
        empty = self._get_json("/api/heat?mode=presence7d")
        self.assertEqual(empty["mode"], "presence7d")
        self.assertEqual(empty["days"], 7)
        self.assertEqual(empty["hours"], 24)
        self.assertEqual(empty["peak"], 0)
        self.assertEqual(len(empty["grid"]), 7)
        self.assertTrue(all(len(row) == 24 and all(v == 0 for v in row) for row in empty["grid"]))

        # Seed detections across today (dd=0), 3 days ago (dd=3), 6 days ago (dd=6),
        # and an out-of-window row 8 days ago (must be excluded).
        now_dt = datetime.datetime.now().replace(minute=15, second=0, microsecond=0)
        today_h = now_dt.hour
        day3_dt = (now_dt - datetime.timedelta(days=3)).replace(hour=14, minute=30)
        day6_dt = (now_dt - datetime.timedelta(days=6)).replace(hour=9, minute=5)
        old_dt = (now_dt - datetime.timedelta(days=8)).replace(hour=12, minute=0)

        conn = sqlite3.connect(self.db_path)
        rows = [
            ("w:aa:bb:cc:dd:ee:01", time.mktime(now_dt.timetuple()), -55.0),
            ("w:aa:bb:cc:dd:ee:02", time.mktime(now_dt.timetuple()) + 10, -62.0),
            ("w:aa:bb:cc:dd:ee:01", time.mktime(day3_dt.timetuple()), -70.0),
            ("w:aa:bb:cc:dd:ee:02", time.mktime(day3_dt.timetuple()) + 5, -71.0),
            ("w:aa:bb:cc:dd:ee:03", time.mktime(day3_dt.timetuple()) + 15, -72.0),
            ("w:aa:bb:cc:dd:ee:01", time.mktime(day6_dt.timetuple()), -80.0),
            ("w:aa:bb:cc:dd:ee:01", time.mktime(old_dt.timetuple()), -65.0),
        ]
        conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()

        res = self._get_json("/api/heat?mode=presence7d")
        self.assertEqual(res["mode"], "presence7d")
        self.assertEqual(len(res["grid"]), 7)
        self.assertTrue(all(len(row) == 24 for row in res["grid"]))
        self.assertEqual(res["grid"][0][today_h], 2)
        self.assertEqual(res["grid"][3][14], 3)
        self.assertEqual(res["grid"][6][9], 1)
        self.assertEqual(res["peak"], 3)
        # Total counted detections must exclude the 8-day-old row.
        total = sum(sum(row) for row in res["grid"])
        self.assertEqual(total, 6)

    def test_default_heat_contract_unchanged(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "TESTAP", 6, 2437, -58, "WPA2", "Test", now - 600, now),
        )
        conn.execute(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            ("w:aa:bb:cc:dd:ee:01", now - 120, -58.0),
        )
        conn.commit()
        conn.close()

        res = self._get_json("/api/heat")
        self.assertNotIn("mode", res)
        self.assertIn("ts", res)
        self.assertIn("t0", res)
        self.assertEqual(res["bucket"], 300)
        self.assertEqual(res["chans"], [6])
        self.assertIn("6", res["grid"])
        self.assertIsInstance(res["grid"]["6"], list)
        self.assertGreaterEqual(sum(res["grid"]["6"]), 1)

    def test_hists_supports_60m_and_1440m_windows(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
            [
                ("w:aa:bb:cc:dd:ee:01", now - 10 * 60, -50.0),
                ("w:aa:bb:cc:dd:ee:01", now - 55 * 60, -68.0),
                ("w:aa:bb:cc:dd:ee:01", now - 120 * 60, -75.0),
            ],
        )
        conn.commit()
        conn.close()

        h40 = self._get_json("/api/hists")
        h60 = self._get_json("/api/hists?mins=60")
        h1440 = self._get_json("/api/hists?mins=1440")
        self.assertEqual(len(h40["w:aa:bb:cc:dd:ee:01"]), 1)
        self.assertEqual(len(h60["w:aa:bb:cc:dd:ee:01"]), 2)
        self.assertEqual(len(h1440["w:aa:bb:cc:dd:ee:01"]), 3)

    def test_index_html_es5_compatible_and_projections_wired(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html_src = fh.read()
        match = re.search(r"<script>(.*)</script>", html_src, re.S)
        self.assertIsNotNone(match, "Expected inline <script> block in deck/index.html")
        js = match.group(1)

        # Chrome 56 WebView ES5 compatibility checks
        forbidden = [
            ("arrow function", r"=>"),
            ("const declaration", r"\bconst\s+"),
            ("let declaration", r"\blet\s+"),
            ("async keyword", r"\basync\b"),
            ("await keyword", r"\bawait\b"),
            ("optional chaining", r"\?\."),
            ("nullish coalescing", r"\?\?"),
            ("template literal", r"`"),
        ]
        for label, pattern in forbidden:
            self.assertIsNone(
                re.search(pattern, js),
                f"Found disallowed ES6+ construct ({label}) in deck/index.html",
            )

        # Syntax check with node if installed
        node_bin = shutil.which("node")
        if node_bin:
            tmp_js = os.path.join(self.tmpdir, "deck_inline.js")
            with open(tmp_js, "w", encoding="utf-8") as fh:
                fh.write(js)
            proc = subprocess.run([node_bin, "--check", tmp_js], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        # Verify expected fixes are wired
        self.assertNotIn("W=544,H=132", js)
        self.assertIn("c.width||524", js)
        self.assertIn('fetch("/api/hists?mins=60")', js)
        self.assertIn('fetch("/api/heat?mode=presence7d")', js)
        self.assertIn("typeof d.ts===\"number\"", js)
        self.assertNotIn("for(var hi=0;hi<nb;hi++)", js)


if __name__ == "__main__":
    unittest.main()
