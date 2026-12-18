#!/usr/bin/env python3
"""Unit and integration tests for 3GPP TS 36.101 EARFCN decoding, multi-band FIELD projection, and LTE contact API."""

import json
import math
import os
import re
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


# Canonical 3GPP TS 36.101 Table 5.7.3-1 midpoints for all 18 UI LTE bands:
# (band, earfcn_midpoint, expected_dl_mhz)
LTE_18_UI_BANDS = [
    ("B1", 300, 2140.0),
    ("B2", 900, 1960.0),
    ("B3", 1575, 1842.5),
    ("B4", 2175, 2132.5),
    ("B5", 2525, 881.5),
    ("B7", 3100, 2655.0),
    ("B8", 3625, 942.5),
    ("B12", 5095, 737.5),
    ("B13", 5230, 751.0),
    ("B14", 5330, 763.0),
    ("B17", 5790, 740.0),
    ("B20", 6300, 806.0),
    ("B25", 8365, 1962.5),
    ("B26", 8865, 876.5),
    ("B28", 9435, 780.5),
    ("B30", 9820, 2355.0),
    ("B66", 66886, 2155.0),
    ("B71", 68761, 634.5),
]

# TDD bands listed in bandOf
LTE_TDD_BANDS = [
    ("B38", 38000, 2595.0),
    ("B41", 40620, 2593.0),
    ("B42", 42590, 3500.0),
    ("B43", 44590, 3700.0),
    ("B48", 55990, 3625.0),
]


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
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


def _extract_js_snippet():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    m_band = re.search(r"(function bandOf\(e\)\{.*?)(?=\nfunction normContacts\()", html, re.S)
    m_field = re.search(r"(var F0=.*?)(?=\nfunction fY\()", html, re.S)
    assert m_band and m_field, "Failed to locate bandOf/bandFreq or FSEG/fX/fInv in deck/index.html"
    return m_band.group(1) + "\n" + m_field.group(1) + "\n"


class TestEarfcnAndFieldProjection(unittest.TestCase):
    def test_earfcn_mhz_all_18_ui_bands_and_tdd(self):
        for band, earfcn, expected_mhz in LTE_18_UI_BANDS + LTE_TDD_BANDS:
            with self.subTest(band=band, earfcn=earfcn):
                got_mhz = deck_server.earfcn_mhz(earfcn)
                self.assertIsNotNone(got_mhz)
                self.assertAlmostEqual(got_mhz, expected_mhz, delta=0.1)
                self.assertEqual(deck_server.earfcn_band(earfcn), band)

    def test_earfcn_invalid_inputs(self):
        for bad in (None, -1, 4999, 70000, "not-a-number", True, False):
            self.assertIsNone(deck_server.earfcn_mhz(bad))
            self.assertEqual(deck_server.earfcn_band(bad), "?")

    def test_client_band_table_and_projection_parity(self):
        js_defs = _extract_js_snippet()
        all_cases = LTE_18_UI_BANDS + LTE_TDD_BANDS
        script = (
            js_defs
            + "\nconst cases = "
            + json.dumps(all_cases)
            + ";\n"
            + """
const out = { bands: [], inv_min: Infinity, inv_all_pos: true, roundtrip_ok: true, wifi_24_frac: 0, wifi_5_frac: 0 };
for (const [band, earfcn, expected] of cases) {
  const gotBand = bandOf(earfcn);
  const fr = bandFreq(gotBand, earfcn);
  const dl = fr ? parseFloat(fr.dl) : null;
  const x = dl !== null ? fX(dl) : null;
  const inv = x !== null ? fInv(x) : null;
  out.bands.push({ band, earfcn, expected, gotBand, dl, x, inv, FW });
  if (dl === null || inv === null || Math.abs(inv - dl) > 0.2) out.roundtrip_ok = false;
}
for (let px = -20; px <= FW + 20; px += 1) {
  const f = fInv(px);
  if (!(f > 0) || !Number.isFinite(Math.log(f))) out.inv_all_pos = false;
  if (f < out.inv_min) out.inv_min = f;
}
out.wifi_24_frac = (fX(2485) - fX(2400)) / FW;
out.wifi_5_frac = (fX(5900) - fX(5150)) / FW;
console.log(JSON.stringify(out));
"""
        )
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)

        self.assertTrue(data["inv_all_pos"], "fInv(px) returned non-positive or invalid frequency")
        self.assertGreaterEqual(data["inv_min"], 600.0)
        self.assertTrue(data["roundtrip_ok"], "fInv(fX(mhz)) failed round-trip accuracy")
        self.assertGreaterEqual(data["wifi_24_frac"], 0.20, "2.4 GHz Wi-Fi segment too narrow")
        self.assertGreaterEqual(data["wifi_5_frac"], 0.25, "5 GHz Wi-Fi segment too narrow")

        for item in data["bands"]:
            with self.subTest(band=item["band"]):
                self.assertEqual(item["gotBand"], item["band"])
                self.assertIsNotNone(item["dl"])
                self.assertAlmostEqual(item["dl"], item["expected"], delta=0.1)
                self.assertGreater(item["x"], 0.0, f"{item['band']} clipped to x=0")
                self.assertLess(item["x"], item["FW"], f"{item['band']} clipped to x=FW")
                # Tap distance metric Math.abs(Math.log(ke.mhz) - Math.log(fInv(fX(ke.mhz)))) <= 0.02
                self.assertLessEqual(abs(math.log(item["dl"]) - math.log(item["inv"])), 0.001)

    def test_events_toggle_rebuilds_field(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('if(k==="wifi"||k==="lte"||k==="evt")buildField();', html)
        self.assertNotIn("X = FREQUENCY (LOG)", html)


class TestFieldBundleAndLteContactApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-lte-token-0123456789abcdef"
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

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_field_bundle_includes_all_18_lte_bands(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        for minute_offset in (1, 2, 3, 4):
            ts = now - minute_offset * 60
            arr = [
                {"pci": 100 + idx, "earfcn": earfcn, "rsrp": -85}
                for idx, (_band, earfcn, _mhz) in enumerate(LTE_18_UI_BANDS)
            ]
            conn.execute("INSERT INTO cells VALUES (?, ?, ?)", (ts, "sim0", json.dumps(arr)))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        lte_keys = {k["k"]: k["mhz"] for k in bundle["keys"] if k["kind"] == "lte"}
        self.assertEqual(len(lte_keys), len(LTE_18_UI_BANDS))
        for idx, (_band, earfcn, expected_mhz) in enumerate(LTE_18_UI_BANDS):
            key = f"L:{100 + idx}:{earfcn}"
            self.assertIn(key, lte_keys)
            self.assertAlmostEqual(lte_keys[key], expected_mhz, delta=0.1)

    def test_contact_api_lte_and_wifi_compatibility(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        # Seed LTE cell observations across 3 distinct days (1 older than 7d, 2 within 7d)
        mib_doc = {"dl_bw": "n50", "phich": "normal", "sched_br": 0, "part_earfcn": 0}
        rows = [
            (now - 9 * 86400, [{"pci": 101, "earfcn": 1575, "rsrp": -92}]),
            (now - 2 * 86400, [{"pci": 101, "earfcn": 1575, "rsrp": -88, "mib": mib_doc}]),
            (now - 120, [{"pci": 101, "earfcn": 1575, "rsrp": -84, "mib": mib_doc}]),
            (now - 60, [{"pci": 202, "earfcn": 5095, "rsrp": -95}]),
        ]
        for ts, arr in rows:
            conn.execute("INSERT INTO cells VALUES (?, ?, ?)", (ts, "sim0", json.dumps(arr)))
        conn.execute("INSERT INTO notes VALUES (?, ?)", ("L:101:1575", "rooftop macro"))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("L:101:1575", now))

        # Seed Wi-Fi row to confirm backward compatibility
        conn.execute(
            "INSERT INTO wifi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:ff", "CorpNet", 6, 2437, -58, "WPA2", "Ubiquiti", now - 3600, now - 30),
        )
        conn.execute("INSERT INTO rssi_hist VALUES (?, ?, ?)", ("w:aa:bb:cc:dd:ee:ff", now - 60, -58))
        conn.commit()
        conn.close()

        status, body = self._get_json("/api/contact?key=L:101:1575")
        self.assertEqual(status, 200)
        self.assertEqual(body["key"], "L:101:1575")
        self.assertTrue(body["watch"])
        self.assertEqual(body["note"], "rooftop macro")
        self.assertEqual(body["active_days_7d"], 2)
        self.assertEqual(len(body["hist"]), 3)
        self.assertEqual(body["hist"][-1][1], -84)

        facts = body["facts"]
        self.assertIsNotNone(facts)
        self.assertEqual(facts["pci"], 101)
        self.assertEqual(facts["earfcn"], 1575)
        self.assertEqual(facts["band"], "B3")
        self.assertAlmostEqual(facts["mhz"], 1842.5, delta=0.1)
        self.assertEqual(facts["hits"], 3)
        self.assertEqual(facts["rsrp"], -84)
        self.assertEqual(facts["mib"], mib_doc)
        self.assertAlmostEqual(facts["first"], now - 9 * 86400, delta=1.0)
        self.assertAlmostEqual(facts["last"], now - 120, delta=1.0)

        # Unknown / malformed LTE keys return 200 with facts=None
        status_miss, body_miss = self._get_json("/api/contact?key=L:999:1575")
        self.assertEqual(status_miss, 200)
        self.assertIsNone(body_miss["facts"])
        self.assertEqual(body_miss["hist"], [])

        status_bad, body_bad = self._get_json("/api/contact?key=L:bad:key")
        self.assertEqual(status_bad, 200)
        self.assertIsNone(body_bad["facts"])

        # Wi-Fi key backward compatibility
        status_w, body_w = self._get_json("/api/contact?key=w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(status_w, 200)
        self.assertEqual(body_w["facts"]["ssid"], "CorpNet")
        self.assertEqual(body_w["facts"]["mhz"], 2437)
        self.assertEqual(len(body_w["hist"]), 1)
        self.assertEqual(body_w["active_days_7d"], 1)


if __name__ == "__main__":
    unittest.main()
