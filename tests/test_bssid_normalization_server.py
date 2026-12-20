#!/usr/bin/env python3
"""Offline unit tests for canonical BSSID normalization in deck/deck_server.py."""

import json
import os
import shutil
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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_server_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE wifi(bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER,
          rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL);
        CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE watch(key TEXT, ts REAL);
        CREATE TABLE notes(key TEXT, txt TEXT);
        CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE cells(ts REAL, sim TEXT, data TEXT);
        """
    )
    conn.commit()
    conn.close()


class TestDeckServerBssidNormalization(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_bssid_server_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_server_db(self.db_path)

        self.token = "test-bssid-norm-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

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

    def test_do_action_normalizes_wifi_keys_and_preserves_lte_keys(self):
        # Watch add uppercase -> stored lowercase
        res = deck_server.do_action(
            {"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:FF"},
            auth_token=self.token,
        )
        self.assertTrue(res["ok"])
        # Watch add LTE key -> preserved as-is
        res_lte = deck_server.do_action(
            {"action": "watch_add", "key": "L:101:1950"},
            auth_token=self.token,
        )
        self.assertTrue(res_lte["ok"])
        # Note set uppercase -> stored lowercase
        res_note = deck_server.do_action(
            {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:FF", "txt": "Lab AP"},
            auth_token=self.token,
        )
        self.assertTrue(res_note["ok"])

        conn = sqlite3.connect(self.db_path)
        try:
            watch_keys = sorted(r[0] for r in conn.execute("SELECT key FROM watch").fetchall())
            notes_rows = conn.execute("SELECT key, txt FROM notes").fetchall()
        finally:
            conn.close()
        self.assertEqual(watch_keys, ["L:101:1950", "w:aa:bb:cc:dd:ee:ff"])
        self.assertEqual(notes_rows, [("w:aa:bb:cc:dd:ee:ff", "Lab AP")])

        # Update note via lowercase key -> still 1 canonical row
        self.assertTrue(
            deck_server.do_action(
                {"action": "note_set", "key": "w:aa:bb:cc:dd:ee:ff", "txt": "Updated AP"},
                auth_token=self.token,
            )["ok"]
        )
        # Watch del via mixed-case key -> removes canonical row, preserves LTE
        self.assertTrue(
            deck_server.do_action(
                {"action": "watch_del", "key": "w:Aa:Bb:Cc:Dd:Ee:Ff"},
                auth_token=self.token,
            )["ok"]
        )
        conn = sqlite3.connect(self.db_path)
        try:
            watch_keys = [r[0] for r in conn.execute("SELECT key FROM watch").fetchall()]
            notes_rows = conn.execute("SELECT key, txt FROM notes").fetchall()
        finally:
            conn.close()
        self.assertEqual(watch_keys, ["L:101:1950"])
        self.assertEqual(notes_rows, [("w:aa:bb:cc:dd:ee:ff", "Updated AP")])

    def test_contact_api_returns_same_canonical_record_for_upper_and_lower_keys(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("AA:BB:CC:DD:EE:FF", "UpperAP", 6, 2437, -54, "WPA2", "Vendor", now - 600, now - 10),
        )
        conn.executemany(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            [
                ("w:AA:BB:CC:DD:EE:FF", now - 300, -64.0),
                ("w:aa:bb:cc:dd:ee:ff", now - 60, -54.0),
                ("L:101:1950", now - 120, -82.0),
            ],
        )
        conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:FF", "HQ Router"))
        conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:FF", now - 500))
        conn.commit()
        conn.close()

        upper_q = urllib.parse.quote("w:AA:BB:CC:DD:EE:FF")
        lower_q = urllib.parse.quote("w:aa:bb:cc:dd:ee:ff")
        res_upper = self._get_json(f"/api/contact?key={upper_q}")
        res_lower = self._get_json(f"/api/contact?key={lower_q}")

        self.assertEqual(res_upper, res_lower)
        self.assertEqual(res_upper["key"], "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(res_upper["facts"]["bssid"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(res_upper["facts"]["ssid"], "UpperAP")
        self.assertEqual(len(res_upper["hist"]), 2)
        self.assertEqual(res_upper["note"], "HQ Router")
        self.assertTrue(res_upper["watch"])
        self.assertEqual(res_upper["active_days_7d"], 1)

        # LTE key lookup remains untouched
        lte_res = self._get_json(f"/api/contact?key={urllib.parse.quote('L:101:1950')}")
        self.assertEqual(lte_res["key"], "L:101:1950")
        self.assertEqual(len(lte_res["hist"]), 1)

    def test_field_bundle_matches_uppercase_and_lowercase_event_markers_and_preserves_lte(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("AA:BB:CC:DD:EE:01", "UpperFieldAP", 6, 2437, -55, "WPA2", "V", now - 600, now - 10),
        )
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:02", "LowerFieldAP", 36, 5180, -60, "WPA2", "V", now - 600, now - 10),
        )
        # 3+ distinct minutes of rssi_hist across mixed cases for AP 01
        conn.executemany(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            [
                ("w:AA:BB:CC:DD:EE:01", now - 300, -60.0),
                ("w:aa:bb:cc:dd:ee:01", now - 240, -58.0),
                ("w:AA:BB:CC:DD:EE:01", now - 180, -55.0),
            ],
        )
        conn.executemany(
            "INSERT INTO events VALUES(?,?,?,?)",
            [
                (now - 200, "wifi", "NEW_BSSID", "AA:BB:CC:DD:EE:01"),
                (now - 100, "watch", "WATCHLIST_SEEN", "w:AA:BB:CC:DD:EE:01"),
                (now - 150, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:02"),
            ],
        )
        conn.executemany(
            "INSERT INTO watch VALUES(?,?)",
            [
                ("w:AA:BB:CC:DD:EE:01", now - 400),
                ("w:aa:bb:cc:dd:ee:01", now - 300),
                ("L:101:1950", now - 300),
            ],
        )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        evt_rules_mhz = {(e["rule"], round(e["mhz"])) for e in bundle["evts"]}
        self.assertIn(("NEW_BSSID", 2437), evt_rules_mhz)
        self.assertIn(("WATCHLIST_SEEN", 2437), evt_rules_mhz)
        self.assertIn(("NEW_BSSID", 5180), evt_rules_mhz)
        self.assertEqual(bundle["watch"], ["w:aa:bb:cc:dd:ee:01", "L:101:1950"])
        wifi_keys = [k["k"] for k in bundle["keys"] if k["kind"] == "wifi"]
        self.assertEqual(wifi_keys, ["w:aa:bb:cc:dd:ee:01"])

    def test_atlas_heat_wifi_rows_insights_hists_and_meta_normalize_mixed_case(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                ("AA:BB:CC:DD:EE:10", "OldName", 6, 2437, -70, "?", "V", now - 1200, now - 600),
                ("aa:bb:cc:dd:ee:10", "NewName", 6, 2437, -50, "WPA2", "V", now - 900, now - 10),
            ],
        )
        # 5 samples in last hour split across upper and lower keys (INSIGHTS_MIN_SAMPLES = 5)
        conn.executemany(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            [
                ("w:AA:BB:CC:DD:EE:10", now - 1000, -70.0),
                ("w:aa:bb:cc:dd:ee:10", now - 750, -64.0),
                ("w:AA:BB:CC:DD:EE:10", now - 500, -60.0),
                ("w:aa:bb:cc:dd:ee:10", now - 250, -56.0),
                ("w:AA:BB:CC:DD:EE:10", now - 100, -50.0),
                ("L:101:1950", now - 200, -80.0),
            ],
        )
        conn.execute("INSERT INTO notes VALUES(?,?)", ("w:AA:BB:CC:DD:EE:10", "Named Contact"))
        conn.execute("INSERT INTO watch VALUES(?,?)", ("w:AA:BB:CC:DD:EE:10", now - 500))
        conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 1000, "wifi", "NEW_BSSID", "AA:BB:CC:DD:EE:10"))
        conn.commit()
        conn.close()

        # wifi_rows()
        wrows = deck_server.wifi_rows(n=10)
        self.assertEqual(len(wrows), 1)
        self.assertEqual(wrows[0]["bssid"], "aa:bb:cc:dd:ee:10")
        self.assertEqual(wrows[0]["ssid"], "NewName")
        self.assertAlmostEqual(wrows[0]["first"], now - 1200, places=2)
        self.assertAlmostEqual(wrows[0]["last"], now - 10, places=2)

        # atlas()
        at = deck_server.atlas(n=10)
        self.assertEqual(len(at), 1)
        self.assertEqual(at[0]["bssid"], "aa:bb:cc:dd:ee:10")
        self.assertEqual(at[0]["hist_n"], 5)
        self.assertEqual(at[0]["sight_n"], 1)
        self.assertEqual(at[0]["label"], "Named Contact")

        # heat()
        ht = deck_server.heat(hours=1, bucket=1800)
        self.assertEqual(ht["chans"], [6])
        self.assertTrue(all(v <= 1 for v in ht["grid"][6]))
        self.assertGreaterEqual(sum(ht["grid"][6]), 1)

        # insights_bundle()
        ins = deck_server.insights_bundle()
        self.assertIn("w:aa:bb:cc:dd:ee:10", ins["contacts"])
        self.assertNotIn("w:AA:BB:CC:DD:EE:10", ins["contacts"])
        c_info = ins["contacts"]["w:aa:bb:cc:dd:ee:10"]
        self.assertEqual(c_info["n"], 5)
        self.assertEqual(c_info["note"], "Named Contact")
        self.assertEqual(c_info["label"], "Named Contact")

        # hists_api()
        hists = self._get_json("/api/hists?mins=40")
        self.assertIn("w:aa:bb:cc:dd:ee:10", hists)
        self.assertNotIn("w:AA:BB:CC:DD:EE:10", hists)
        self.assertEqual(len(hists["w:aa:bb:cc:dd:ee:10"]), 5)
        self.assertIn("L:101:1950", hists)

        # meta_api()
        meta = self._get_json("/api/meta")
        self.assertEqual(meta["watch"], ["w:aa:bb:cc:dd:ee:10"])
        self.assertEqual(meta["occ"], {"2.4G": 1})
        self.assertEqual(meta["presence_1h"], 2)  # w:aa:bb:cc:dd:ee:10 + L:101:1950


if __name__ == "__main__":
    unittest.main()
