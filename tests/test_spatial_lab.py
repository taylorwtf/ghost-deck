#!/usr/bin/env python3
"""Unit and integration tests for deck/lab room-level RSSI fingerprinting and /api/lab/spatial endpoints."""

import json
import os
import re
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
from lab.spatial import DEFAULT_ROOMS, SpatialLabEngine  # noqa: E402


def _init_rf_db(db_path, rows=None):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    conn.commit()
    conn.close()


def _replace_wifi_rows(db_path, rows):
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM wifi")
    if rows:
        conn.executemany(
            "INSERT INTO wifi(bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    conn.commit()
    conn.close()


class TestSpatialLabEngine(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lab_")
        self.rf_db = os.path.join(self.tmpdir, "rf.db")
        self.lab_db = os.path.join(self.tmpdir, "spatial_lab.db")
        _init_rf_db(self.rf_db)

    def test_auto_init_and_standby_uncalibrated(self):
        engine = SpatialLabEngine(lab_db_path=self.lab_db, rf_db_path=self.rf_db)
        self.assertFalse(os.path.exists(self.lab_db))
        state = engine.get_spatial_state()
        self.assertTrue(os.path.exists(self.lab_db))
        self.assertEqual(state["status"], "STANDBY_UNCALIBRATED")
        self.assertIsNone(state["matched_room"])
        self.assertEqual(state["confidence"], 0.0)
        self.assertEqual(state["calibrated_rooms"], 0)
        self.assertEqual(state["total_rooms"], len(DEFAULT_ROOMS))
        self.assertIsNone(state["meters_per_grid_unit"])

    def test_weighted_knn_deterministic_and_standby_no_signal(self):
        now = time.time()
        engine = SpatialLabEngine(lab_db_path=self.lab_db, rf_db_path=self.rf_db)

        # Calibrate kitchen
        kitchen_scan = [
            ("AA:BB:CC:00:00:01", "AP1", 1, 2412, -42, "WPA2", "V", now, now),
            ("AA:BB:CC:00:00:02", "AP2", 6, 2437, -78, "WPA2", "V", now, now),
            ("AA:BB:CC:00:00:03", "AP3", 11, 2462, -65, "WPA2", "V", now, now),
        ]
        _replace_wifi_rows(self.rf_db, kitchen_scan)
        res1 = engine.calibrate_room("kitchen", meters_per_grid_unit=0.25, now=now)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["bssid_count"], 3)
        self.assertEqual(res1["spatial"]["status"], "STANDBY_UNCALIBRATED")
        self.assertEqual(res1["spatial"]["calibrated_rooms"], 1)
        self.assertEqual(res1["spatial"]["meters_per_grid_unit"], 0.25)

        # Calibrate bedroom
        bedroom_scan = [
            ("AA:BB:CC:00:00:01", "AP1", 1, 2412, -80, "WPA2", "V", now, now),
            ("AA:BB:CC:00:00:02", "AP2", 6, 2437, -40, "WPA2", "V", now, now),
            ("AA:BB:CC:00:00:03", "AP3", 11, 2462, -68, "WPA2", "V", now, now),
        ]
        _replace_wifi_rows(self.rf_db, bedroom_scan)
        res2 = engine.calibrate_room("bedroom", now=now + 1)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["spatial"]["status"], "ACTIVE")
        self.assertEqual(res2["spatial"]["matched_room"], "bedroom")
        self.assertEqual(res2["spatial"]["matched_bssids"], 3)
        self.assertGreater(res2["spatial"]["confidence"], 0.7)

        # Live scan near kitchen -> deterministically matches kitchen
        live_near_kitchen = [
            ("aa:bb:cc:00:00:01", "AP1", 1, 2412, -44, "WPA2", "V", now, now + 2),
            ("aa:bb:cc:00:00:02", "AP2", 6, 2437, -76, "WPA2", "V", now, now + 2),
            ("aa:bb:cc:00:00:03", "AP3", 11, 2462, -64, "WPA2", "V", now, now + 2),
        ]
        _replace_wifi_rows(self.rf_db, live_near_kitchen)
        s_a = engine.get_spatial_state(now=now + 2)
        s_b = engine.get_spatial_state(now=now + 2)
        self.assertEqual(s_a, s_b)
        self.assertEqual(s_a["status"], "ACTIVE")
        self.assertEqual(s_a["matched_room"], "kitchen")
        self.assertEqual(s_a["matched_room_name"], "Kitchen")
        self.assertEqual(s_a["matched_bssids"], 3)
        self.assertAlmostEqual(sum(r["score"] for r in s_a["rooms"]), 1.0, places=3)

        # Zero overlapping BSSIDs -> STANDBY_NO_SIGNAL
        non_overlapping = [
            ("FF:EE:DD:00:00:99", "OTHER", 1, 2412, -50, "WPA2", "V", now, now + 3),
        ]
        _replace_wifi_rows(self.rf_db, non_overlapping)
        s_no_overlap = engine.get_spatial_state(now=now + 3)
        self.assertEqual(s_no_overlap["status"], "STANDBY_NO_SIGNAL")
        self.assertIsNone(s_no_overlap["matched_room"])
        self.assertEqual(s_no_overlap["confidence"], 0.0)

        # Stale Wi-Fi rows -> STANDBY_NO_SIGNAL
        _replace_wifi_rows(self.rf_db, kitchen_scan)
        s_stale = engine.get_spatial_state(now=now + 600)
        self.assertEqual(s_stale["status"], "STANDBY_NO_SIGNAL")
        self.assertEqual(s_stale["live_bssids"], 0)

    def test_reads_rf_db_in_readonly_mode(self):
        now = time.time()
        _replace_wifi_rows(
            self.rf_db,
            [("11:22:33:44:55:66", "RO_NET", 1, 2412, -55, "WPA2", "V", now, now)],
        )
        # Switch rf.db to DELETE journal mode and chmod 0444 to prove mode=ro works on read-only file
        conn = sqlite3.connect(self.rf_db)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()
        os.chmod(self.rf_db, 0o444)
        try:
            engine = SpatialLabEngine(lab_db_path=self.lab_db, rf_db_path=self.rf_db)
            res = engine.calibrate_room("hallway", now=now)
            self.assertTrue(res["ok"])
            self.assertEqual(res["bssid_count"], 1)
        finally:
            os.chmod(self.rf_db, 0o644)


class TestSpatialLabHTTP(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lab_http_")
        self.rf_db = os.path.join(self.tmpdir, "rf.db")
        self.lab_db = os.path.join(self.tmpdir, "spatial_lab.db")
        _init_rf_db(self.rf_db)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "spatial-lab-test-token-abcdef0123456789"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_labdb = deck_server.SPATIAL_LAB_DB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.rf_db
        deck_server.SPATIAL_LAB_DB = self.lab_db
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
        deck_server.SPATIAL_LAB_DB = self._orig_labdb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file

    def _req(self, method, path, body=None, token=None):
        hdrs = {}
        if token is not None:
            hdrs["X-Deck-Token"] = token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_auth_enforced_on_spatial_endpoints(self):
        st, _ = self._req("GET", "/api/lab/spatial")
        self.assertEqual(st, 401)
        st, _ = self._req("GET", "/api/lab/spatial", token="wrong-token")
        self.assertEqual(st, 401)
        st, _ = self._req("POST", "/api/lab/spatial/calibrate", body={"room_id": "kitchen"})
        self.assertEqual(st, 401)

    def test_calibrate_validation_and_end_to_end_matching(self):
        # Initial GET auto-initializes spatial_lab.db -> STANDBY_UNCALIBRATED
        st, body = self._req("GET", "/api/lab/spatial", token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(body["status"], "STANDBY_UNCALIBRATED")

        # Unknown room_id -> HTTP 400
        st, err = self._req(
            "POST", "/api/lab/spatial/calibrate", body={"room_id": "attic"}, token=self.token
        )
        self.assertEqual(st, 400)
        self.assertFalse(err["ok"])

        # Invalid meters_per_grid_unit -> HTTP 400
        st, err = self._req(
            "POST",
            "/api/lab/spatial/calibrate",
            body={"room_id": "kitchen", "meters_per_grid_unit": -2},
            token=self.token,
        )
        self.assertEqual(st, 400)

        # Valid room_id with 0 live Wi-Fi rows -> HTTP 409 STANDBY_NO_SIGNAL
        st, err = self._req(
            "POST", "/api/lab/spatial/calibrate", body={"room_id": "kitchen"}, token=self.token
        )
        self.assertEqual(st, 409)
        self.assertEqual(err["status"], "STANDBY_NO_SIGNAL")

        # Seed live Wi-Fi for living_room and calibrate
        now = time.time()
        _replace_wifi_rows(
            self.rf_db,
            [
                ("AA:00:00:00:00:01", "LR_AP", 1, 2412, -41, "WPA2", "V", now, now),
                ("AA:00:00:00:00:02", "BR_AP", 6, 2437, -82, "WPA2", "V", now, now),
            ],
        )
        st, res = self._req(
            "POST", "/api/lab/spatial/calibrate", body={"room_id": "living_room"}, token=self.token
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["spatial"]["status"], "STANDBY_UNCALIBRATED")

        # Seed live Wi-Fi for bedroom and calibrate
        _replace_wifi_rows(
            self.rf_db,
            [
                ("AA:00:00:00:00:01", "LR_AP", 1, 2412, -84, "WPA2", "V", now, now),
                ("AA:00:00:00:00:02", "BR_AP", 6, 2437, -39, "WPA2", "V", now, now),
            ],
        )
        st, res = self._req(
            "POST", "/api/lab/spatial/calibrate", body={"room_id": "bedroom"}, token=self.token
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["spatial"]["status"], "ACTIVE")
        self.assertEqual(res["spatial"]["matched_room"], "bedroom")

        # GET /api/lab/spatial confirms live match
        st, spatial = self._req("GET", "/api/lab/spatial", token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(spatial["status"], "ACTIVE")
        self.assertEqual(spatial["matched_room"], "bedroom")
        self.assertEqual(spatial["matched_bssids"], 2)


class TestFrontendContracts(unittest.TestCase):
    def test_map_es56_token_wrapper_covers_api_lab(self):
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn('"/api/lab/"', html_src)

    def test_amap_es56_has_rf_lab_layer_and_chrome56_safe_syntax(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
            js_src = fh.read()
        self.assertIn('<g id="gRfLab"></g>', js_src)
        self.assertIn('id="bRfLab"', js_src)
        self.assertIn('fetch("/api/lab/spatial"', js_src)
        self.assertIn('fetch("/api/lab/spatial/calibrate"', js_src)
        # Ensure no optional chaining or nullish coalescing or dynamic import in amap_es56.js
        self.assertIsNone(re.search(r"\?\.[A-Za-z_\[]", js_src))
        self.assertIsNone(re.search(r"\?\?", js_src))
        self.assertIsNone(re.search(r"\bimport\s*\(", js_src))


if __name__ == "__main__":
    unittest.main()
