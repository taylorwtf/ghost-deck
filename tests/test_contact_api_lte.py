#!/usr/bin/env python3
"""Unit and integration tests for LTE contact lookups in /api/contact."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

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
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, earfcn INT, data TEXT)")
    conn.commit()
    return conn


class TestContactApiLTE(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_contact_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.token = "test-contact-api-token-0123456789abcdef"

        conn = _init_db(self.db_path)
        now = time.time()
        self.t1 = now - 3600
        self.t2 = now - 1800
        self.t3 = now - 60

        # Seed LTE cell observations across two days/timestamps
        conn.execute(
            "INSERT INTO cells VALUES (?, ?, ?)",
            (self.t1, "ABSENT", json.dumps([
                {"pci": 312, "earfcn": 2100, "rssi": -72, "src": "diag"},
                {"pci": 99, "earfcn": 1675, "rssi": -80, "src": "diag"},
            ])),
        )
        conn.execute(
            "INSERT INTO cells VALUES (?, ?, ?)",
            (self.t2, "ABSENT", json.dumps([
                {"pci": 312, "earfcn": 2100, "rsrp": -68, "src": "diag"},
            ])),
        )
        conn.execute(
            "INSERT INTO cells VALUES (?, ?, ?)",
            (self.t3, "ABSENT", json.dumps([
                {"pci": 312, "earfcn": 2100, "src": "diag"},
            ])),
        )
        conn.execute(
            "INSERT INTO sib1 VALUES (?, ?, ?, ?)",
            (self.t2, 312, 2100, json.dumps({
                "cell_id": 12345678,
                "tac": 4201,
                "mcc": "310",
                "mnc": "410",
            })),
        )
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("L:312:2100", self.t2))
        conn.execute("INSERT INTO notes VALUES (?, ?)", ("L:312:2100", "roof sector"))

        # Seed Wi-Fi row for backward compatibility test
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:ff", "HomeNet", 6, 2437, -58, "WPA2", "Ubiquiti", self.t1, self.t3),
        )
        conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:aa:bb:cc:dd:ee:ff", self.t1, -60))
        conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:aa:bb:cc:dd:ee:ff", self.t3, -58))
        conn.commit()
        conn.close()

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

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_lte_contact_lookup_with_k_param(self):
        status, data = self._get_json("/api/contact?k=" + urllib.parse.quote("L:312:2100"))
        self.assertEqual(status, 200)
        self.assertEqual(data["key"], "L:312:2100")
        self.assertIsNotNone(data["facts"])
        facts = data["facts"]
        self.assertEqual(facts["pci"], 312)
        self.assertEqual(facts["earfcn"], 2100)
        self.assertEqual(facts["band"], "B4")
        self.assertAlmostEqual(facts["mhz"], 2630.0, places=1)
        self.assertEqual(facts["obs"], 3)
        self.assertEqual(facts["cell_id"], 12345678)
        self.assertEqual(facts["tac"], 4201)
        self.assertEqual(facts["mcc"], "310")
        self.assertEqual(facts["mnc"], "410")
        self.assertAlmostEqual(facts["first"], self.t1, places=2)
        self.assertAlmostEqual(facts["last"], self.t3, places=2)

        # Signal history populated newest-first with 3 entries
        self.assertEqual(len(data["hist"]), 3)
        self.assertEqual(data["hist"][0][1], -45)
        self.assertEqual(data["hist"][1][1], -68)
        self.assertEqual(data["hist"][2][1], -72)
        self.assertTrue(data["watch"])
        self.assertEqual(data["note"], "roof sector")
        self.assertGreaterEqual(data["active_days_7d"], 1)

    def test_lte_contact_lookup_with_key_param(self):
        status, data = self._get_json("/api/contact?key=" + urllib.parse.quote("L:99:1675"))
        self.assertEqual(status, 200)
        self.assertIsNotNone(data["facts"])
        self.assertEqual(data["facts"]["pci"], 99)
        self.assertEqual(data["facts"]["earfcn"], 1675)
        self.assertEqual(data["facts"]["band"], "B3")
        self.assertEqual(data["facts"]["rssi"], -80)
        self.assertEqual(len(data["hist"]), 1)
        self.assertEqual(data["hist"][0][1], -80)
        self.assertFalse(data["watch"])

    def test_lte_contact_missing_and_malformed_keys(self):
        status, data = self._get_json("/api/contact?k=L:999:9999")
        self.assertEqual(status, 200)
        self.assertIsNone(data["facts"])
        self.assertEqual(data["hist"], [])

        status2, data2 = self._get_json("/api/contact?k=L:bad")
        self.assertEqual(status2, 200)
        self.assertIsNone(data2["facts"])
        self.assertEqual(data2["hist"], [])

    def test_wifi_contact_backward_compatible(self):
        status, data = self._get_json("/api/contact?key=" + urllib.parse.quote("w:aa:bb:cc:dd:ee:ff"))
        self.assertEqual(status, 200)
        self.assertEqual(data["key"], "w:aa:bb:cc:dd:ee:ff")
        facts = data["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(
            set(facts.keys()),
            {"bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"},
        )
        self.assertEqual(facts["ssid"], "HomeNet")
        self.assertEqual(facts["mhz"], 2437)
        self.assertEqual(len(data["hist"]), 2)
        self.assertEqual(data["active_days_7d"], 1)


if __name__ == "__main__":
    unittest.main()
