#!/usr/bin/env python3
"""Multi-node regression tests for local-node default scoping and ?node_id= filtering
on /api/insights, /api/hists, /api/contact, and /api/hist."""

import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rfdb_fleet  # noqa: E402


def _init_multinode_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v',
            PRIMARY KEY(node_id, bssid)
        );
        CREATE TABLE rssi_hist(
            key TEXT, ts REAL, v REAL,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v'
        );
        CREATE TABLE phy(
            ts REAL, rssi INT,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v'
        );
        CREATE TABLE cells(
            ts REAL, sim TEXT, data TEXT,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v'
        );
        CREATE TABLE events(
            ts REAL, src TEXT, kind TEXT, data TEXT,
            node_id TEXT NOT NULL DEFAULT 'tb-x704v'
        );
        CREATE TABLE notes(key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE watch(key TEXT PRIMARY KEY, ts REAL);
        CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        CREATE INDEX idx_rssi_hist_node_ts ON rssi_hist(node_id, ts);
        CREATE INDEX idx_phy_node_ts ON phy(node_id, ts);
        CREATE INDEX idx_cells_node_ts ON cells(node_id, ts);
        """
    )
    rfdb_fleet.ensure_rssi_hist_keys(conn)
    conn.commit()
    return conn


def _init_legacy_db(db_path):
    """Legacy single-node schema without node_id columns or rssi_hist_keys."""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE wifi(
            bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER,
            rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL
        );
        CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE phy(ts REAL, rssi INT);
        CREATE TABLE cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE notes(key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE watch(key TEXT PRIMARY KEY, ts REAL);
        CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        """
    )
    conn.commit()
    return conn


class TestTelemetryNodeScoping(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_node_scoping_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        self._orig_s2_db = deck_server.s2_db
        self._orig_token = deck_server.AUTH_TOKEN
        self.token = "test-node-scoping-token"
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        deck_server.RFDB = self._orig_rfdb
        deck_server.s2_db = self._orig_s2_db
        deck_server.AUTH_TOKEN = self._orig_token
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path, headers={"X-Deck-Token": self.token})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body)
        finally:
            conn.close()

    def test_two_node_stationary_emitters_have_zero_slope_and_no_cross_node_distortion(self):
        """Reproduces multi-node RSSI/PHY interleaving and verifies zero false alerts or synthetic averages."""
        now = int(time.time())
        local_nid = deck_server.get_local_node_id()
        scout_nid = "scout"
        conn = _init_multinode_db(self.db_path)
        try:
            bssid_recede = "aa:bb:cc:00:00:01"
            bssid_approach = "aa:bb:cc:00:00:02"
            bssid_steady = "aa:bb:cc:00:00:03"
            key_recede = f"w:{bssid_recede}"
            key_approach = f"w:{bssid_approach}"
            key_steady = f"w:{bssid_steady}"

            for bssid, ssid, local_rssi, scout_rssi in (
                (bssid_recede, "StationaryA", -45, -65),
                (bssid_approach, "StationaryB", -65, -45),
                (bssid_steady, "StationaryC", -45, -65),
            ):
                conn.execute(
                    "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (bssid, f"{ssid}_LOCAL", 6, 2437, local_rssi, "WPA2", "VendorL", now - 3600, now - 5, local_nid),
                )
                conn.execute(
                    "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (bssid, f"{ssid}_SCOUT", 6, 2437, scout_rssi, "WPA2", "VendorS", now - 3600, now - 5, scout_nid),
                )

            rows = []
            # Stationary emitter 1: local sees -45 dBm for full hour; scout joins for second half at -65 dBm.
            # Cross-node pooling would produce a false receding slope (~ -14.6 dB/h).
            for i in range(60):
                ts = float(now - 3540 + i * 60)
                rows.append((key_recede, ts, -45.0, local_nid))
                if i >= 30:
                    rows.append((key_recede, ts + 5.0, -65.0, scout_nid))

            # Stationary emitter 2: local sees -65 dBm for full hour; scout joins for second half at -45 dBm.
            # Cross-node pooling would produce a false approaching slope (~ +16 dB/h).
            for i in range(60):
                ts = float(now - 3540 + i * 60)
                rows.append((key_approach, ts, -65.0, local_nid))
                if i >= 30:
                    rows.append((key_approach, ts + 5.0, -45.0, scout_nid))

            # Stationary emitter 3: both nodes observe interleaved for 40m at -45 dBm vs -65 dBm.
            # Cross-node pooling would produce 20 dB sawtooth jumps (40m) and synthetic -55.0 dBm buckets (24h).
            for i in range(30):
                ts = float(now - 1800 + i * 60)
                rows.append((key_steady, ts, -45.0, local_nid))
                rows.append((key_steady, ts + 10.0, -65.0, scout_nid))

            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )

            # Multi-node PHY rows: local at -70 dBm, scout at -95 dBm (>400 rows each to exercise decimation too).
            phy_rows = []
            for i in range(450):
                ts = float(now - 45000 + i * 90)
                phy_rows.append((ts, -70, local_nid))
                phy_rows.append((ts + 15.0, -95, scout_nid))
            conn.executemany("INSERT INTO phy(ts, rssi, node_id) VALUES (?,?,?)", phy_rows)

            # Multi-node cells rows: local sees PCI 101, scout sees PCI 202 and 203.
            conn.execute(
                "INSERT INTO cells(ts, sim, data, node_id) VALUES (?,?,?,?)",
                (now - 1200, "ABSENT", json.dumps([{"pci": 101, "earfcn": 600}]), local_nid),
            )
            conn.execute(
                "INSERT INTO cells(ts, sim, data, node_id) VALUES (?,?,?,?)",
                (
                    now - 1200,
                    "ABSENT",
                    json.dumps([{"pci": 202, "earfcn": 600}, {"pci": 203, "earfcn": 600}]),
                    scout_nid,
                ),
            )
            conn.commit()

            # Verify EXPLAIN QUERY PLAN for _INSIGHTS_AGG_NODE_SQL uses idx_rssi_hist_keys_node_last_ts
            cur_h = int(now // 3600)
            sql, params = deck_server._insights_agg_query_spec(now, cur_h, node_id=local_nid)
            plan_text = "\n".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            self.assertIn("idx_rssi_hist_keys_node_last_ts", plan_text)
            self.assertIn("idx_rssi_hist_key_ts", plan_text)
            self.assertNotIn("SCAN rssi_hist", plan_text)
        finally:
            conn.close()

        # 1. /api/insights default (local node) -> 0.0 slope, empty approaching/receding
        ins_local = deck_server.insights_bundle()
        self.assertEqual(ins_local["approaching"], [])
        self.assertEqual(ins_local["receding"], [])
        for k, expected_rssi, expected_label in (
            (key_recede, -45.0, "StationaryA_LOCAL"),
            (key_approach, -65.0, "StationaryB_LOCAL"),
            (key_steady, -45.0, "StationaryC_LOCAL"),
        ):
            self.assertEqual(ins_local["contacts"][k]["slope"], 0.0)
            self.assertEqual(ins_local["contacts"][k]["last_rssi"], expected_rssi)
            self.assertEqual(ins_local["contacts"][k]["label"], expected_label)

        # /api/insights?node_id=scout -> scout-only telemetry, 0.0 slope
        status, ins_scout = self._get(f"/api/insights?node_id={scout_nid}")
        self.assertEqual(status, 200)
        self.assertEqual(ins_scout["approaching"], [])
        self.assertEqual(ins_scout["receding"], [])
        self.assertEqual(ins_scout["contacts"][key_recede]["last_rssi"], -65.0)
        self.assertEqual(ins_scout["contacts"][key_approach]["last_rssi"], -45.0)
        self.assertEqual(ins_scout["contacts"][key_steady]["label"], "StationaryC_SCOUT")

        # 2. /api/hists default (40m & 24h) -> strictly -45.0 dBm, no 20 dB jumps, no synthetic -55.0 dBm
        for mins in (40, 1440):
            status, hists_local = self._get(f"/api/hists?mins={mins}")
            self.assertEqual(status, 200)
            vals_local = [pt[1] for pt in hists_local[key_steady]]
            self.assertTrue(vals_local)
            self.assertEqual(set(vals_local), {-45.0})

            status, hists_scout = self._get(f"/api/hists?mins={mins}&node_id={scout_nid}")
            self.assertEqual(status, 200)
            vals_scout = [pt[1] for pt in hists_scout[key_steady]]
            self.assertTrue(vals_scout)
            self.assertEqual(set(vals_scout), {-65.0})

        # 3. /api/contact default vs ?node_id=scout -> no sawtooth jumps, node-scoped wifi facts
        status, contact_local = self._get(f"/api/contact?key={key_steady}")
        self.assertEqual(status, 200)
        self.assertEqual(contact_local["facts"]["ssid"], "StationaryC_LOCAL")
        self.assertEqual(contact_local["facts"]["rssi"], -45)
        self.assertEqual({pt[1] for pt in contact_local["hist"]}, {-45.0})

        status, contact_scout = self._get(f"/api/contact?key={key_steady}&node_id={scout_nid}")
        self.assertEqual(status, 200)
        self.assertEqual(contact_scout["facts"]["ssid"], "StationaryC_SCOUT")
        self.assertEqual(contact_scout["facts"]["rssi"], -65)
        self.assertEqual({pt[1] for pt in contact_scout["hist"]}, {-65.0})

        # 4. /api/hist default vs ?node_id=scout -> single-node PHY & cells, preserved top-level keys
        status, hist_local = self._get("/api/hist")
        self.assertEqual(status, 200)
        self.assertEqual(set(hist_local.keys()), {"phy", "cellcounts", "events"})
        self.assertEqual({pt[1] for pt in hist_local["phy"]}, {-70})
        self.assertEqual(sum(c[1] for c in hist_local["cellcounts"]), 1)

        status, hist_scout = self._get(f"/api/hist?node_id={scout_nid}")
        self.assertEqual(status, 200)
        self.assertEqual(hist_scout["node_id"], scout_nid)
        self.assertEqual({pt[1] for pt in hist_scout["phy"]}, {-95})
        self.assertEqual(sum(c[1] for c in hist_scout["cellcounts"]), 2)

        # Direct _query_hist_phy() default call also scopes to local node (both n<=400 and n>400)
        ro = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            phy_decimated = deck_server._query_hist_phy(ro, now - 86400)
            self.assertEqual(len(phy_decimated), 400)
            self.assertEqual({pt[1] for pt in phy_decimated}, {-70})

            phy_small = deck_server._query_hist_phy(ro, now - 5000)
            self.assertTrue(0 < len(phy_small) <= 400)
            self.assertEqual({pt[1] for pt in phy_small}, {-70})
        finally:
            ro.close()

    def test_first_seen_cache_and_arrival_detection_are_isolated_per_node(self):
        """A key seen >24h ago on scout must still be detected as a new arrival on the local node."""
        now = int(time.time())
        local_nid = deck_server.get_local_node_id()
        scout_nid = "scout"
        key = "w:aa:bb:cc:dd:ee:99"

        conn = _init_multinode_db(self.db_path)
        try:
            rows = [
                # Scout saw this key 48h ago (not an arrival for scout) and also recently
                (key, float(now - 2 * 86400), -62.0, scout_nid),
            ]
            for i in range(6):
                rows.append((key, float(now - 300 + i * 30), -62.0, scout_nid))
                # Local node only started seeing it 5 minutes ago (IS an arrival for local)
                rows.append((key, float(now - 300 + i * 30), -50.0, local_nid))
            conn.executemany(
                "INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        # Query scout first so _FIRST_SEEN_CACHE gets populated for (scout, key)
        ins_scout = deck_server.insights_bundle(node_id=scout_nid)
        self.assertIn(key, ins_scout["contacts"])
        self.assertNotIn(key, ins_scout["arrivals"])

        # Query local node next; must NOT reuse scout's cached older timestamp
        ins_local = deck_server.insights_bundle()
        self.assertIn(key, ins_local["contacts"])
        self.assertIn(key, ins_local["arrivals"])

        with deck_server._FIRST_SEEN_LOCK:
            self.assertIn((scout_nid, key), deck_server._FIRST_SEEN_CACHE)
            self.assertIn((local_nid, key), deck_server._FIRST_SEEN_CACHE)

    def test_invalid_node_id_returns_400_on_all_four_endpoints(self):
        conn = _init_multinode_db(self.db_path)
        conn.close()

        for path in (
            "/api/insights?node_id=../bad",
            "/api/hists?mins=40&node_id=../bad",
            "/api/contact?key=w:aa:bb:cc:dd:ee:01&node_id=../bad",
            "/api/hist?node_id=../bad",
        ):
            with self.subTest(path=path):
                status, body = self._get(path)
                self.assertEqual(status, 400)
                self.assertEqual(body, {"ok": False, "err": "invalid_node_id"})

    def test_legacy_db_without_node_id_column_returns_local_by_default_and_empty_for_remote(self):
        now = int(time.time())
        bssid = "aa:bb:cc:dd:ee:77"
        key = f"w:{bssid}"
        conn = _init_legacy_db(self.db_path)
        try:
            conn.execute(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
                (bssid, "LegacyAP", 11, 2462, -58, "WPA2", "LegacyVendor", now - 3600, now - 10),
            )
            for i in range(6):
                conn.execute(
                    "INSERT INTO rssi_hist(key, ts, v) VALUES (?,?,?)",
                    (key, float(now - 600 + i * 60), -58.0),
                )
            conn.execute("INSERT INTO phy(ts, rssi) VALUES (?,?)", (float(now - 120), -74))
            conn.execute(
                "INSERT INTO cells(ts, sim, data) VALUES (?,?,?)",
                (float(now - 120), "ABSENT", json.dumps([{"pci": 404, "earfcn": 600}])),
            )
            conn.commit()
        finally:
            conn.close()

        # Default (local node) reads all legacy rows transparently
        status, ins_def = self._get("/api/insights")
        self.assertEqual(status, 200)
        self.assertIn(key, ins_def["contacts"])
        self.assertEqual(ins_def["contacts"][key]["label"], "LegacyAP")

        for mins in (40, 1440):
            status, hists_def = self._get(f"/api/hists?mins={mins}")
            self.assertEqual(status, 200)
            self.assertIn(key, hists_def)

        status, contact_def = self._get(f"/api/contact?key={key}")
        self.assertEqual(status, 200)
        self.assertEqual(contact_def["facts"]["ssid"], "LegacyAP")
        self.assertEqual(len(contact_def["hist"]), 6)
        self.assertEqual(contact_def["active_days_7d"], 1)

        status, hist_def = self._get("/api/hist")
        self.assertEqual(status, 200)
        self.assertEqual(set(hist_def.keys()), {"phy", "cellcounts", "events"})
        self.assertEqual(len(hist_def["phy"]), 1)
        self.assertEqual(len(hist_def["cellcounts"]), 1)

        # Remote node_id against legacy DB returns empty series
        status, ins_rem = self._get("/api/insights?node_id=scout")
        self.assertEqual(status, 200)
        self.assertEqual(ins_rem["contacts"], {})
        self.assertEqual(ins_rem["arrivals"], [])
        self.assertEqual(ins_rem["approaching"], [])
        self.assertEqual(ins_rem["receding"], [])

        for mins in (40, 1440):
            status, hists_rem = self._get(f"/api/hists?mins={mins}&node_id=scout")
            self.assertEqual(status, 200)
            self.assertEqual(hists_rem, {})

        status, contact_rem = self._get(f"/api/contact?key={key}&node_id=scout")
        self.assertEqual(status, 200)
        self.assertIsNone(contact_rem["facts"])
        self.assertEqual(contact_rem["hist"], [])
        self.assertEqual(contact_rem["active_days_7d"], 0)

        status, hist_rem = self._get("/api/hist?node_id=scout")
        self.assertEqual(status, 200)
        self.assertEqual(hist_rem["node_id"], "scout")
        self.assertEqual(hist_rem["phy"], [])
        self.assertEqual(hist_rem["cellcounts"], [])


if __name__ == "__main__":
    unittest.main()
