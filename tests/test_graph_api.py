#!/usr/bin/env python3
"""Unit and integration tests for Ghost Deck /api/graph endpoint and graph_bundle()."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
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
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.commit()
    conn.close()


class TestGraphAPI(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_graph_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "graph-test-token-0123456789abcdef"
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

    def _get(self, path, authed=True, headers=None):
        hdrs = dict(headers or {})
        if authed:
            hdrs["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_unauthenticated_graph_returns_401(self):
        code, body = self._get("/api/graph", authed=False)
        self.assertEqual(code, 401)
        self.assertFalse(body.get("ok", True))

    def test_bad_host_returns_403(self):
        code, _ = self._get("/api/graph", authed=True, headers={"Host": "evil.example"})
        self.assertEqual(code, 403)

    def test_empty_db_returns_valid_empty_graph(self):
        code, data = self._get("/api/graph")
        self.assertEqual(code, 200)
        self.assertEqual(data["mins"], 240)
        self.assertEqual(data["nb"], 0)
        self.assertEqual(data["nodes"], [])
        self.assertEqual(data["edges"], [])

    def test_mins_clamping_and_default(self):
        code, d_low = self._get("/api/graph?mins=5")
        self.assertEqual(code, 200)
        self.assertEqual(d_low["mins"], 40)

        code, d_high = self._get("/api/graph?mins=9999")
        self.assertEqual(code, 200)
        self.assertEqual(d_high["mins"], 1440)

        code, d_bad = self._get("/api/graph?mins=notanumber")
        self.assertEqual(code, 200)
        self.assertEqual(d_bad["mins"], 240)

    def test_same_ssid_and_copres_edges_and_hidden_ignored(self):
        now = time.time()
        # Construct 9 distinct 5-minute buckets strictly within [now - 2400, now]
        bucket_ts = [now - 2395 + b * 299 for b in range(9)]
        base = bucket_ts[0]
        conn = sqlite3.connect(self.db_path)

        # Two APs sharing valid SSID "CorpNet" (always present across all 9 buckets -> non-transient)
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "CorpNet", 6, 2437, -55, "WPA2", "Cisco", base, now),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:02", "CorpNet", 36, 5180, -60, "WPA2", "Cisco", base, now),
        )
        # Three APs with ignored SSIDs: "", "?", "<hidden>"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("11:22:33:44:55:01", "", 1, 2412, -70, "WPA2", "V", base, now),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("11:22:33:44:55:02", "?", 1, 2412, -70, "WPA2", "V", base, now),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("11:22:33:44:55:03", "<hidden>", 1, 2412, -70, "WPA2", "V", base, now),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("11:22:33:44:55:04", "<hidden>", 11, 2462, -72, "WPA2", "V", base, now),
        )
        # Two transient devices co-present in buckets 1, 2, 3 (3 buckets < 0.5*9=4.5, min_w=max(2,min(6,int(9*0.35)))=3)
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("de:ad:be:ef:00:01", "PhoneA", 6, 2437, -62, "WPA2", "Apple", base + 300, base + 900),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("de:ad:be:ef:00:02", "WatchA", 6, 2437, -64, "WPA2", "Apple", base + 300, base + 900),
        )
        # Watchlist entry
        conn.execute("INSERT INTO watch VALUES (?,?)", ("w:de:ad:be:ef:00:01", now))

        # Populate rssi_hist
        for b in range(9):
            ts = bucket_ts[b]
            for bssid in (
                "aa:bb:cc:dd:ee:01",
                "aa:bb:cc:dd:ee:02",
                "11:22:33:44:55:01",
                "11:22:33:44:55:02",
                "11:22:33:44:55:03",
                "11:22:33:44:55:04",
            ):
                conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:" + bssid, ts, -60))

        for b in (1, 2, 3):
            ts = bucket_ts[b]
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:de:ad:be:ef:00:01", ts, -62))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:de:ad:be:ef:00:02", ts, -64))

        conn.commit()
        conn.close()

        code, data = self._get("/api/graph?mins=40")
        self.assertEqual(code, 200)
        self.assertEqual(data["mins"], 40)
        self.assertEqual(data["nb"], 9)

        nodes_by_k = {n["k"]: (idx, n) for idx, n in enumerate(data["nodes"])}
        self.assertIn("w:aa:bb:cc:dd:ee:01", nodes_by_k)
        self.assertIn("w:aa:bb:cc:dd:ee:02", nodes_by_k)
        self.assertIn("w:de:ad:be:ef:00:01", nodes_by_k)
        self.assertIn("w:de:ad:be:ef:00:02", nodes_by_k)

        # Verify watched flag and transient classification
        self.assertTrue(nodes_by_k["w:de:ad:be:ef:00:01"][1]["watched"])
        self.assertTrue(nodes_by_k["w:de:ad:be:ef:00:01"][1]["transient"])
        self.assertFalse(nodes_by_k["w:aa:bb:cc:dd:ee:01"][1]["watched"])
        self.assertFalse(nodes_by_k["w:aa:bb:cc:dd:ee:01"][1]["transient"])
        self.assertEqual(nodes_by_k["w:aa:bb:cc:dd:ee:01"][1]["label"], "CorpNet")

        # Verify same-SSID edge exists for CorpNet APs
        ssid_edges = [e for e in data["edges"] if e["kind"] == "ssid"]
        corp_pair = {nodes_by_k["w:aa:bb:cc:dd:ee:01"][0], nodes_by_k["w:aa:bb:cc:dd:ee:02"][0]}
        self.assertTrue(any({e["a"], e["b"]} == corp_pair for e in ssid_edges))
        # Hidden / empty / "?" SSIDs must NOT produce ssid edges
        self.assertEqual(len(ssid_edges), 1)

        # Verify co-presence edge exists for transient contacts even on 40-min window
        copres_edges = [e for e in data["edges"] if e["kind"] == "copres"]
        trans_pair = {nodes_by_k["w:de:ad:be:ef:00:01"][0], nodes_by_k["w:de:ad:be:ef:00:02"][0]}
        self.assertTrue(any({e["a"], e["b"]} == trans_pair and e["w"] == 3 for e in copres_edges))

    def test_top_30_node_cap(self):
        now = time.time()
        base = (int(now // 300) - 10) * 300 + 10
        conn = sqlite3.connect(self.db_path)
        for idx in range(45):
            k = f"w:aa:00:00:00:00:{idx:02x}"
            for b in range(4):
                conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (k, base + b * 300, -70))
        conn.commit()
        conn.close()

        code, data = self._get("/api/graph?mins=240")
        self.assertEqual(code, 200)
        self.assertLessEqual(len(data["nodes"]), 30)


if __name__ == "__main__":
    unittest.main()
