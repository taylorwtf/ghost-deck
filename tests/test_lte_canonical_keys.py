#!/usr/bin/env python3
"""Unit and UI tests for canonical LTE contact keys (L:<pci>:<earfcn>) and signal history."""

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
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _init_seeded_db(db_path, sib1_with_earfcn=True):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi("
        "bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes(key TEXT, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)")
    if sib1_with_earfcn:
        conn.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL, pci INTEGER, earfcn INTEGER, data TEXT)")
    else:
        conn.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL, pci INTEGER, data TEXT)")
    conn.commit()
    return conn


class TestLtePollRssiHist(unittest.TestCase):
    """Tests for rf_collector.lte_poll writing canonical LTE samples to rssi_hist."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_poll_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.db = _init_seeded_db(self.db_path)
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.side_path = os.path.join(self.tmpdir, "rf_state.json")
        self._orig_lte_state = rf_collector.LTE_STATE
        self._orig_side = rf_collector.SIDE
        self._orig_hist_t = dict(rf_collector.HIST_T)
        rf_collector.LTE_STATE = self.lte_state_path
        rf_collector.SIDE = self.side_path
        rf_collector.HIST_T.clear()

    def tearDown(self):
        self.db.close()
        rf_collector.LTE_STATE = self._orig_lte_state
        rf_collector.SIDE = self._orig_side
        rf_collector.HIST_T.clear()
        rf_collector.HIST_T.update(self._orig_hist_t)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_lte_poll_writes_canonical_and_fallback_keys_with_signal_levels_and_rate_limit(self):
        t0 = 1700000000.0
        payload = {
            "status": "LIVE",
            "state": "DIAG_SIB_LIVE",
            "diag_decode_ts": t0 - 10,
            "cells": [
                {"pci": 123, "earfcn": 5110, "rsrp": -92.5},
                {"pci": 123, "earfcn": 5230, "rssi": -78},
                {"pci": 456, "earfcn": 900},  # presence-only -> bounded presence level
                {"pci": 789, "rsrp": -88},    # no earfcn -> c:789 fallback
                {"pci": 0, "earfcn": 5110, "rsrp": 0},  # pci=0 valid, rsrp=0 invalid -> presence
            ],
        }
        with open(self.lte_state_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

        st = {}
        with mock.patch.object(rf_collector.time, "time", return_value=t0), \
             mock.patch.object(rf_collector.trusted_io, "read_rf_state", return_value=(None, [])):
            rf_collector.lte_poll(self.db, st)

        rows = self.db.execute("SELECT key, ts, v FROM rssi_hist ORDER BY key").fetchall()
        by_key = {k: (ts, v) for k, ts, v in rows}
        self.assertEqual(
            set(by_key.keys()),
            {"L:123:5110", "L:123:5230", "L:456:900", "c:789", "L:0:5110"},
        )
        self.assertAlmostEqual(by_key["L:123:5110"][1], -92.5)
        self.assertAlmostEqual(by_key["L:123:5230"][1], -78.0)
        self.assertAlmostEqual(by_key["L:456:900"][1], rf_collector.LTE_PRESENCE_LEVEL)
        self.assertAlmostEqual(by_key["c:789"][1], -88.0)
        self.assertAlmostEqual(by_key["L:0:5110"][1], rf_collector.LTE_PRESENCE_LEVEL)

        # Within 60s window: rate-limited, no new inserts
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 30.0), \
             mock.patch.object(rf_collector.trusted_io, "read_rf_state", return_value=(None, [])):
            rf_collector.lte_poll(self.db, st)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 5)

        # After 60s window: writes next sample
        with mock.patch.object(rf_collector.time, "time", return_value=t0 + 61.0), \
             mock.patch.object(rf_collector.trusted_io, "read_rf_state", return_value=(None, [])):
            rf_collector.lte_poll(self.db, st)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 10)

    def test_lte_poll_records_sidecar_cells_in_rssi_hist(self):
        t0 = 1700001000.0
        side_cells = [{"pci": 321, "earfcn": 5110, "rsrp": -81}]
        with mock.patch.object(rf_collector.time, "time", return_value=t0), \
             mock.patch.object(rf_collector.trusted_io, "read_rf_state", return_value=("READY", side_cells)):
            rf_collector.lte_poll(self.db, {})

        rows = self.db.execute("SELECT key, v FROM rssi_hist").fetchall()
        self.assertEqual(rows, [("L:321:5110", -81.0)])


class TestDeckServerLteCanonicalApis(unittest.TestCase):
    """Tests for contact_api, do_action, field_bundle, and insights_bundle with LTE keys."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_api_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.conn = _init_seeded_db(self.db_path, sib1_with_earfcn=True)
        self.conn.close()

        self.token = "test-lte-canonical-token-0123456789abcdef"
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

    def test_contact_api_returns_lte_facts_sib1_hist_active_days_and_avoids_pci_collision(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        # Two carriers sharing PCI 123 on different EARFCNs
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 3600, "READY", json.dumps([
                {"pci": 123, "earfcn": 5110, "rsrp": -90},
                {"pci": 123, "earfcn": 5230, "rsrp": -72},
            ])),
        )
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 120, "READY", json.dumps([
                {"pci": 123, "earfcn": 5110, "rsrp": -84},
            ])),
        )
        conn.execute(
            "INSERT INTO sib1 VALUES (?,?,?,?)",
            (now - 600, 123, 5110, json.dumps({"cell_id": 111111, "tac": 1001, "mcc": 310, "mnc": 410})),
        )
        conn.execute(
            "INSERT INTO sib1 VALUES (?,?,?,?)",
            (now - 500, 123, 5230, json.dumps({"cell_id": 222222, "tac": 2002, "mcc": 311, "mnc": 480})),
        )
        # 2 distinct days in rssi_hist for L:123:5110
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("L:123:5110", now - 86400 - 60, -91.0))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("L:123:5110", now - 300, -86.0))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("L:123:5110", now - 60, -84.0))
        # Legacy watch & note stored under c:123
        conn.execute("INSERT INTO watch VALUES (?,?)", ("c:123", now - 1000))
        conn.execute("INSERT INTO notes VALUES (?,?)", ("c:123", "legacy tower note"))
        conn.commit()
        conn.close()

        d1 = self._get_json("/api/contact?key=L:123:5110")
        self.assertEqual(d1["key"], "L:123:5110")
        self.assertIsNotNone(d1["facts"])
        self.assertEqual(d1["facts"]["pci"], 123)
        self.assertEqual(d1["facts"]["earfcn"], 5110)
        self.assertAlmostEqual(d1["facts"]["mhz"], 739.0, places=1)
        self.assertAlmostEqual(d1["facts"]["rssi"], -84.0)
        self.assertEqual(d1["facts"]["cell_id"], 111111)
        self.assertEqual(d1["facts"]["tac"], 1001)
        self.assertEqual(d1["facts"]["mcc"], 310)
        self.assertEqual(d1["facts"]["mnc"], 410)
        self.assertIsNotNone(d1["facts"]["first"])
        self.assertIsNotNone(d1["facts"]["last"])
        self.assertEqual(len(d1["hist"]), 3)
        self.assertEqual(d1["active_days_7d"], 2)
        self.assertTrue(d1["watch"])
        self.assertEqual(d1["note"], "legacy tower note")

        # Carrier 2 on same PCI 123 gets its own SIB1 identity (no collision)
        d2 = self._get_json("/api/contact?key=L:123:5230")
        self.assertIsNotNone(d2["facts"])
        self.assertEqual(d2["facts"]["earfcn"], 5230)
        self.assertAlmostEqual(d2["facts"]["mhz"], 751.0, places=1)
        self.assertEqual(d2["facts"]["cell_id"], 222222)
        self.assertEqual(d2["facts"]["tac"], 2002)
        self.assertEqual(d2["facts"]["mcc"], 311)
        self.assertEqual(d2["facts"]["mnc"], 480)

        # Legacy key c:123 also resolves facts, hist, watch, and note
        d_leg = self._get_json("/api/contact?key=c:123")
        self.assertIsNotNone(d_leg["facts"])
        self.assertEqual(d_leg["facts"]["pci"], 123)
        self.assertEqual(d_leg["facts"]["earfcn"], 5110)
        self.assertEqual(d_leg["facts"]["cell_id"], 111111)
        self.assertEqual(len(d_leg["hist"]), 3)
        self.assertTrue(d_leg["watch"])
        self.assertEqual(d_leg["note"], "legacy tower note")

    def test_contact_api_merges_decoded_cells_cache_and_preserves_wifi(self):
        now = time.time()
        with open(os.path.join(self.sent_dir, "decoded_cells.json"), "w", encoding="utf-8") as fh:
            json.dump(
                [{"pci": 77, "earfcn": 900, "rsrp": -79, "cell_id": 77777, "tac": 707, "mcc": 310, "mnc": 260, "t": now - 90}],
                fh,
            )
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "CORP-WIFI", 6, 2437, -55, "WPA2", "Acme", now - 500, now - 10),
        )
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 120, -58.0))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 60, -55.0))
        conn.commit()
        conn.close()

        lte = self._get_json("/api/contact?key=L:77:900")
        self.assertIsNotNone(lte["facts"])
        self.assertEqual(lte["facts"]["cell_id"], 77777)
        self.assertEqual(lte["facts"]["tac"], 707)
        self.assertAlmostEqual(lte["facts"]["mhz"], 1960.0, places=1)

        wifi = self._get_json("/api/contact?key=w:aa:bb:cc:dd:ee:01")
        self.assertEqual(wifi["facts"]["ssid"], "CORP-WIFI")
        self.assertEqual(wifi["facts"]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(len(wifi["hist"]), 2)

    def test_do_action_migrates_legacy_watch_and_notes_on_update_and_delete(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?,?)", ("c:123", now - 500))
        conn.execute("INSERT INTO notes VALUES (?,?)", ("c:123", "old note"))
        conn.commit()
        conn.close()

        # Updating note under canonical key migrates c:123 -> L:123:5110
        res = deck_server.do_action({"action": "note_set", "key": "L:123:5110", "txt": "updated note"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        conn = sqlite3.connect(self.db_path)
        notes_rows = conn.execute("SELECT key, txt FROM notes").fetchall()
        conn.close()
        self.assertEqual(notes_rows, [("L:123:5110", "updated note")])

        # Adding watch under canonical key migrates c:123 -> L:123:5110
        res = deck_server.do_action({"action": "watch_add", "key": "L:123:5110"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        conn = sqlite3.connect(self.db_path)
        watch_keys = [r[0] for r in conn.execute("SELECT key FROM watch").fetchall()]
        conn.close()
        self.assertEqual(watch_keys, ["L:123:5110"])

        # Re-seed legacy c:123 and verify watch_del on L:123:5110 removes both
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO watch VALUES (?,?)", ("c:123", now - 100))
        conn.commit()
        conn.close()
        res = deck_server.do_action({"action": "watch_del", "key": "L:123:5110"}, auth_token=self.token)
        self.assertTrue(res["ok"])
        conn = sqlite3.connect(self.db_path)
        watch_keys = [r[0] for r in conn.execute("SELECT key FROM watch").fetchall()]
        conn.close()
        self.assertEqual(watch_keys, [])

    def test_field_bundle_includes_rssi_hist_lte_and_resolves_legacy_watch(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        # LTE emitter present only in rssi_hist (4 samples across distinct minutes)
        for i in range(4):
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("L:123:5110", now - (i + 1) * 120, -82.0))
        # Legacy watch entry c:123
        conn.execute("INSERT INTO watch VALUES (?,?)", ("c:123", now - 300))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("L:123:5110", by_key)
        self.assertEqual(by_key["L:123:5110"]["kind"], "lte")
        self.assertAlmostEqual(by_key["L:123:5110"]["mhz"], 739.0, places=1)
        self.assertEqual(by_key["L:123:5110"]["label"], "PCI 123")
        # Legacy c:123 watch resolves to include canonical L:123:5110
        self.assertIn("L:123:5110", bundle["watch"])

    def test_insights_bundle_includes_friendly_lte_labels_and_legacy_notes(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        for i in range(6):
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("L:123:5110", now - (6 - i) * 120, -90.0 + i * 2.0))
            conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("L:456:900", now - (6 - i) * 120, -85.0))
        conn.execute("INSERT INTO notes VALUES (?,?)", ("c:456", "SECTOR NORTH"))
        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        self.assertIn("L:123:5110", bundle["contacts"])
        self.assertEqual(bundle["contacts"]["L:123:5110"]["label"], "PCI 123")
        self.assertIn("L:456:900", bundle["contacts"])
        self.assertEqual(bundle["contacts"]["L:456:900"]["label"], "SECTOR NORTH")
        self.assertTrue(bundle["contacts"]["L:456:900"]["labeled"])


class TestIndexHtmlLteCanonicalKeys(unittest.TestCase):
    """Static ES5 and Node harness tests for canonical LTE keys in deck/index.html."""

    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_norm_contacts_and_watch_helpers_are_strict_es5_and_canonical(self):
        m_norm = re.search(r"function normContacts\(\)\{.*?\nvar TM_HISTS=", self.html, re.S)
        self.assertIsNotNone(m_norm)
        norm_src = m_norm.group(0).rsplit("\nvar TM_HISTS=", 1)[0]

        m_helpers = re.search(r"function lteLegacyKey\(k\)\{.*?\nvar INS=", self.html, re.S)
        self.assertIsNotNone(m_helpers)
        helpers_src = m_helpers.group(0).rsplit("\nvar INS=", 1)[0]

        for name, src in (("normContacts", norm_src), ("lteHelpers", helpers_src)):
            self.assertNotIn("=>", src, f"{name} must not use arrow functions")
            self.assertNotRegex(src, r"\b(let|const)\b", f"{name} must not use let/const")
            self.assertNotIn("`", src, f"{name} must not use template literals")
            self.assertNotIn("...", src, f"{name} must not use spread syntax")

        harness = (
            r"""
var NOW = 1700000000000;
function bandOf(e){ return e===5110 ? "B12" : "?"; }
function bandFreq(b, e){ return b==="B12" ? {dl:"739.0", ul:"709.0"} : null; }
var M = {
  state: {
    lte_cells: [
      { pci: 123, earfcn: 5110, rsrp: -84, t: 1700000000 },
      { pci: 123, earfcn: 5230, rsrp: -76, t: 1700000000 },
      { pci: 789, rsrp: -88, t: 1700000000 }
    ]
  },
  wifi: [
    { bssid: "aa:bb:cc:dd:ee:01", ssid: "TEST-AP", mhz: 2437, chan: 6, rssi: -55, first: 1699999000, last: 1700000000 }
  ]
};
%s
%s
var cons = normContacts();
var res = {
  skeys: cons.map(function(c){ return c.skey; }),
  legacyWatchMatch: isWatchedKey("L:123:5110", {"c:123": 1}),
  canonWatchMatch: isWatchedKey("L:123:5110", {"L:123:5110": 1}),
  otherEarfcnNoFalseMatch: isWatchedKey("L:123:5230", {"L:123:5110": 1}),
  listLegacyMatch: isKeyInWatchList("L:123:5110", ["c:123"]),
  listCanonMatch: isKeyInWatchList("L:123:5110", ["L:123:5110"])
};
console.log(JSON.stringify(res));
"""
            % (helpers_src, norm_src)
        )
        proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\n{proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertEqual(out["skeys"], ["L:123:5110", "L:123:5230", "c:789", "w:aa:bb:cc:dd:ee:01"])
        self.assertTrue(out["legacyWatchMatch"])
        self.assertTrue(out["canonWatchMatch"])
        self.assertFalse(out["otherEarfcnNoFalseMatch"])
        self.assertTrue(out["listLegacyMatch"])
        self.assertTrue(out["listCanonMatch"])


if __name__ == "__main__":
    unittest.main()
