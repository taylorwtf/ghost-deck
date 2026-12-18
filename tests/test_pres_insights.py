#!/usr/bin/env python3
"""Unit tests for 24-hour presence buckets in /api/insights and PRES client invariants."""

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
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.commit()
    return conn


class TestInsights24hBuckets(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pres_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.conn = _init_db(self.db_path)
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        self.conn.close()
        deck_server.RFDB = self._orig_rfdb

    def test_insights_bundle_returns_24h_buckets_aligned_to_current_hour(self):
        # Fix time to an exact mid-hour timestamp: hour 500000 + 1800s (30m into the hour)
        fixed_now = 500000 * 3600 + 1800.0
        now_h = int(fixed_now // 3600)

        self.conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "Beacon-Alpha", 6, 2437, -42, "WPA2", "Test", fixed_now - 72000, fixed_now - 10),
        )

        # Insert samples across multiple hours:
        # - 2 samples in hour now_h - 24 (within 86400s of fixed_now, but outside 24 clock-hour buckets 0..23)
        # - 1 sample in hour now_h - 23 (bucket index 0)
        # - 3 samples in hour now_h - 12 (bucket index 11)
        # - 2 samples in hour now_h - 2 (bucket index 21)
        # - 4 samples in current hour now_h (bucket index 23)
        # - 1 future sample in hour now_h + 1 (out of range, ignored)
        rows = [
            ("w:aa:bb:cc:dd:ee:01", (now_h - 24) * 3600 + 2000, -70),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 24) * 3600 + 2500, -68),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 23) * 3600 + 100, -65),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 12) * 3600 + 100, -60),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 12) * 3600 + 200, -58),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 12) * 3600 + 300, -55),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 2) * 3600 + 100, -50),
            ("w:aa:bb:cc:dd:ee:01", (now_h - 2) * 3600 + 200, -48),
            ("w:aa:bb:cc:dd:ee:01", now_h * 3600 + 100, -45),
            ("w:aa:bb:cc:dd:ee:01", now_h * 3600 + 400, -42),
            ("w:aa:bb:cc:dd:ee:01", now_h * 3600 + 800, -40),
            ("w:aa:bb:cc:dd:ee:01", now_h * 3600 + 1200, -38),
            ("w:aa:bb:cc:dd:ee:01", (now_h + 1) * 3600 + 100, -35),
        ]
        self.conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        self.conn.commit()

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            bundle = deck_server.insights_bundle()

        # Backward-compatible top-level keys
        for k in ("now", "contacts", "arrivals", "approaching", "receding"):
            self.assertIn(k, bundle)

        contact = bundle["contacts"]["w:aa:bb:cc:dd:ee:01"]
        # Backward-compatible contact keys
        for k in ("n", "last_ago", "slope", "dwell_h", "close", "close_ago", "label", "h24"):
            self.assertIn(k, contact)

        self.assertEqual(contact["label"], "Beacon-Alpha")
        self.assertEqual(len(contact["h24"]), 24)
        expected = [0] * 24
        expected[0] = 1   # now_h - 23
        expected[11] = 3  # now_h - 12
        expected[21] = 2  # now_h - 2
        expected[23] = 4  # now_h
        self.assertEqual(contact["h24"], expected)

    def test_insights_bundle_populates_h24_beyond_60_contacts(self):
        fixed_now = 500000 * 3600 + 1800.0
        now_h = int(fixed_now // 3600)

        rows = []
        # Create 75 contacts (more than hists_api's 60-key cap), each with 5 samples 5 hours ago
        for idx in range(75):
            key = f"w:00:11:22:33:44:{idx:02x}"
            for s in range(5):
                rows.append((key, (now_h - 5) * 3600 + s * 60, -60 - (idx % 20)))
        self.conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        self.conn.commit()

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            bundle = deck_server.insights_bundle()

        self.assertEqual(len(bundle["contacts"]), 75)
        for idx in range(75):
            key = f"w:00:11:22:33:44:{idx:02x}"
            h24 = bundle["contacts"][key]["h24"]
            self.assertEqual(len(h24), 24)
            self.assertEqual(h24[18], 5)  # 23 - 5 = 18
            self.assertEqual(sum(h24), 5)

    def test_api_insights_endpoint_serves_h24(self):
        fixed_now = time.time()
        now_h = int(fixed_now // 3600)
        rows = [
            ("w:11:22:33:44:55:66", (now_h - 3) * 3600 + i * 30, -55 + i)
            for i in range(6)
        ]
        self.conn.executemany("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", rows)
        self.conn.commit()

        token = "test-insights-token-0123456789"
        orig_token = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = token
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/insights",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("w:11:22:33:44:55:66", data["contacts"])
            h24 = data["contacts"]["w:11:22:33:44:55:66"]["h24"]
            self.assertEqual(len(h24), 24)
            self.assertEqual(h24[20], 6)
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.AUTH_TOKEN = orig_token


class TestPresIndexHtmlInvariants(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            self.html = fh.read()

    def test_single_var_pres_declaration(self):
        # Ensure PRES is declared with `var` only once (in the Stage3 pro layer)
        matches = re.findall(r"\bvar\b[^;\n]*\bPRES\b\s*=", self.html)
        self.assertEqual(len(matches), 1, f"Expected 1 var PRES declaration, found: {matches}")
        self.assertNotIn("var PRES=null;", self.html)

    def test_fm_keeps_40m_default_hists_poll(self):
        m = re.search(r"function fm\(\)\{.*?\n\}", self.html, re.S)
        if not m:
            # fm() is compact across lines 1204-1215
            m = re.search(r"function fm\(\)\{.*?catch\(function\(\)\{\}\);\}", self.html, re.S)
        self.assertIsNotNone(m, "Could not locate function fm() in deck/index.html")
        fm_body = m.group(0)
        self.assertIn('fetch("/api/hists")', fm_body)
        self.assertNotIn("mins=1440", fm_body)


if __name__ == "__main__":
    unittest.main()
