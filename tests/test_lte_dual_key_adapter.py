#!/usr/bin/env python3
"""Unit tests for the backend dual-key adapter for LTE Contact Drawer and Spectrum Field."""

import json
import os
import shutil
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
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz REAL, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, earfcn INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sib1_pci_ts ON sib1(pci, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)")
    conn.commit()
    return conn


class TestLteDualKeyAdapter(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_dual_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        _init_db(self.db_path).close()

        self.token = "test-lte-dual-key-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_sent = deck_server.SENT
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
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
        deck_server.SENT = self._orig_sent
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

    def _post_action(self, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/api/action",
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_dual_key_lookup_synthesizes_cells_hist_and_active_days_when_rssi_hist_empty(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        # Seed cells across 3 distinct days within 7d, plus 1 stale row >7d ago; NO rssi_hist rows.
        t_old = now - 9 * 86400.0
        t_d2 = now - 2 * 86400.0
        t_d1 = now - 1 * 86400.0
        t_d0_a = now - 600.0
        t_d0_b = now - 300.0
        rows = [
            (t_old, "READY", json.dumps([{"pci": 123, "earfcn": 5110, "rsrp": -105}])),
            (t_d2, "READY", json.dumps([{"pci": 123, "earfcn": 5110, "rsrp": -98}])),
            (t_d1, "READY", json.dumps([{"pci": 123, "earfcn": 5110, "rssi": -72}])),
            (t_d0_a, "READY", json.dumps([{"pci": 123, "earfcn": 5110, "rsrp": -91, "rssi": -66}])),
            (t_d0_b, "READY", json.dumps([{"pci": 123, "earfcn": 5110, "rsrp": -88, "rssi": -63}])),
        ]
        conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", rows)
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (t_d0_b, 123, 5110, json.dumps({"cell_id": 1234567, "tac": 4321, "mcc": "310", "mnc": "410"})),
        )
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("c:123", now - 60.0))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("c:123", "B12 sector"))
        conn.commit()
        conn.close()

        res_c = self._get_json("/api/contact?key=c:123")
        res_l = self._get_json("/api/contact?key=L:123:5110")

        self.assertEqual(res_c, res_l)
        self.assertEqual(res_c["key"], "c:123")
        self.assertTrue(res_c["watch"])
        self.assertEqual(res_c["note"], "B12 sector")

        facts = res_c["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(facts["pci"], 123)
        self.assertEqual(facts["earfcn"], 5110)
        self.assertAlmostEqual(facts["mhz"], 739.0, places=1)
        self.assertEqual(facts["rssi"], -63)
        self.assertEqual(facts["cell_id"], 1234567)
        self.assertEqual(facts["tac"], 4321)
        self.assertEqual(facts["mcc"], "310")
        self.assertEqual(facts["mnc"], "410")

        # Old (>7d) row excluded; 4 rows within 7d synthesized in ascending chronological order
        self.assertEqual(
            res_c["hist"],
            [
                [round(t_d2), -98],
                [round(t_d1), -72],
                [round(t_d0_a), -91],
                [round(t_d0_b), -88],
            ],
        )
        self.assertEqual(res_c["active_days_7d"], 3)

    def test_cells_history_synthesis_caps_at_720_and_counts_earlier_active_days(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        # 1 presence-only row 3 days ago (no rsrp/rssi) -> must still count in active_days_7d
        t_3d = now - 3 * 86400.0
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (t_3d, "READY", json.dumps([{"pci": 222, "earfcn": 5110}])),
        )
        # 800 rows within the last 3 hours (same day) -> hist capped at newest 720
        start_today = now - 800 * 10.0
        rows = [
            (
                start_today + i * 10.0,
                "READY",
                json.dumps([{"pci": 222, "earfcn": 5110, "rsrp": -100 + (i % 20)}]),
            )
            for i in range(800)
        ]
        conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", rows)
        conn.commit()
        conn.close()

        res = self._get_json("/api/contact?key=c:222")
        self.assertEqual(len(res["hist"]), 720)
        # Chronological ascending and contains the newest 720 samples (indices 80..799)
        self.assertEqual(res["hist"][0][0], round(start_today + 80 * 10.0))
        self.assertEqual(res["hist"][-1][0], round(start_today + 799 * 10.0))
        self.assertGreaterEqual(res["active_days_7d"], 2)

    def test_rssi_hist_takes_precedence_over_cells_synthesis(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 120.0, "READY", json.dumps([{"pci": 333, "earfcn": 5110, "rsrp": -102}])),
        )
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:333", now - 60.0, -85.0))
        conn.commit()
        conn.close()

        res = self._get_json("/api/contact?key=c:333")
        self.assertEqual(res["hist"], [[round(now - 60.0), -85.0]])
        self.assertEqual(res["active_days_7d"], 1)

    def test_decoded_cells_json_populates_missing_facts_and_respects_earfcn(self):
        now = float(int(time.time()))
        dec_path = os.path.join(self.sent_dir, "decoded_cells.json")
        with open(dec_path, "w", encoding="utf-8") as fh:
            json.dump(
                [
                    {
                        "pci": 444,
                        "earfcn": 5110,
                        "rsrp": -89,
                        "rssi": -64,
                        "cell_id": 998877,
                        "tac": 5432,
                        "mcc": "310",
                        "mnc": "260",
                        "mib_t": now - 120.0,
                    }
                ],
                fh,
            )

        res_c = self._get_json("/api/contact?key=c:444")
        res_l = self._get_json("/api/contact?key=L:444:5110")
        self.assertEqual(res_c, res_l)
        self.assertIsNotNone(res_c["facts"])
        self.assertEqual(res_c["facts"]["pci"], 444)
        self.assertEqual(res_c["facts"]["earfcn"], 5110)
        self.assertAlmostEqual(res_c["facts"]["mhz"], 739.0, places=1)
        self.assertEqual(res_c["facts"]["rssi"], -64)
        self.assertEqual(res_c["facts"]["cell_id"], 998877)
        self.assertEqual(res_c["facts"]["tac"], 5432)
        self.assertEqual(res_c["facts"]["mcc"], "310")
        self.assertEqual(res_c["facts"]["mnc"], "260")

        # Different EARFCN must NOT splice decoded_cells.json from EARFCN 5110
        res_other = self._get_json("/api/contact?key=L:444:66786")
        self.assertIsNone(res_other["facts"])

    def test_field_bundle_expands_canonical_lte_watch_to_matching_track_keys(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        base_t = now - 600
        # Seed >=3 distinct minutes for PCI 248 on two carriers and PCI 101 on one carrier
        for idx in range(4):
            ts = base_t + idx * 120
            payload = [
                {"pci": 248, "earfcn": 66786, "rsrp": -90 + idx},
                {"pci": 248, "earfcn": 5110, "rsrp": -96 + idx},
                {"pci": 101, "earfcn": 1950, "rsrp": -84 + idx},
            ]
            conn.execute("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", (ts, "READY", json.dumps(payload)))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("c:248", now - 30))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        self.assertIn("c:248", bundle["watch"])
        self.assertIn("L:248:66786", bundle["watch"])
        self.assertIn("L:248:5110", bundle["watch"])
        self.assertNotIn("L:101:1950", bundle["watch"])
        self.assertEqual(len(bundle["watch"]), len(set(bundle["watch"])))

        # Watch toggle via Spectrum Field L:<pci>:<earfcn> persists under c:<pci> and reflects in both views
        self.assertEqual(self._post_action({"action": "watch_add", "key": "L:101:1950"}), {"ok": True})
        self.assertEqual(self._post_action({"action": "note_set", "key": "L:101:1950", "txt": "From Field"}), {"ok": True})
        with sqlite3.connect(self.db_path) as check:
            self.assertEqual([r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")], ["c:101", "c:248"])
            self.assertEqual(check.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(), [("c:101", "From Field")])

        bundle2 = deck_server.field_bundle()
        self.assertIn("c:101", bundle2["watch"])
        self.assertIn("L:101:1950", bundle2["watch"])
        c101 = self._get_json("/api/contact?key=c:101")
        l101 = self._get_json("/api/contact?key=L:101:1950")
        self.assertTrue(c101["watch"])
        self.assertEqual(c101["note"], "From Field")
        self.assertEqual(c101, l101)


if __name__ == "__main__":
    unittest.main()
