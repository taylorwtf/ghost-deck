#!/usr/bin/env python3
"""Unit and integration tests for 3GPP TS 36.101 EARFCN conversion and FIELD projection."""

import json
import math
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


# Standard 3GPP TS 36.101 Table 5.7.3-1 downlink reference bands:
# (band, lo, hi, f_low_mhz)
STANDARD_3GPP_BANDS = [
    ("B1", 0, 599, 2110.0),
    ("B2", 600, 1199, 1930.0),
    ("B3", 1200, 1949, 1805.0),
    ("B4", 1950, 2399, 2110.0),
    ("B5", 2400, 2649, 869.0),
    ("B7", 2750, 3449, 2620.0),
    ("B8", 3450, 3799, 925.0),
    ("B12", 5010, 5179, 729.0),
    ("B13", 5180, 5279, 746.0),
    ("B14", 5280, 5379, 758.0),
    ("B17", 5730, 5849, 734.0),
    ("B20", 6150, 6449, 791.0),
    ("B25", 8040, 8689, 1930.0),
    ("B26", 8690, 9039, 859.0),
    ("B28", 9210, 9659, 758.0),
    ("B30", 9770, 9869, 2350.0),
    ("B38", 37750, 38249, 2570.0),
    ("B40", 38650, 39649, 2300.0),
    ("B41", 39650, 41589, 2496.0),
    ("B42", 41590, 43589, 3400.0),
    ("B48", 55240, 56739, 3550.0),
    ("B66", 66436, 67335, 2110.0),
    ("B71", 68586, 68935, 617.0),
]

# The 16 common LTE bands referenced in the LTE projection audit:
AUDIT_16_BANDS = [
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
    ("B28", 9435, 780.5),
    ("B66", 66886, 2155.0),
    ("B71", 68761, 634.5),
]


def _init_field_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.commit()
    conn.close()


class TestEarfcnTable(unittest.TestCase):
    def test_all_supported_3gpp_bands_and_boundaries(self):
        for band, lo, hi, f_low in STANDARD_3GPP_BANDS:
            mid = (lo + hi) // 2
            for earfcn in (lo, mid, hi):
                expected_mhz = round(f_low + 0.1 * (earfcn - lo), 1)
                info = deck_server.earfcn_info(earfcn)
                self.assertIsNotNone(info, f"Expected info for {band} EARFCN {earfcn}")
                self.assertEqual(info["band"], band, f"Wrong band for EARFCN {earfcn}")
                self.assertLessEqual(
                    abs(info["mhz"] - expected_mhz),
                    0.05,
                    f"{band} EARFCN {earfcn}: got {info['mhz']} MHz, expected {expected_mhz} MHz",
                )
                self.assertEqual(deck_server.earfcn_mhz(earfcn), info["mhz"])

    def test_audit_16_bands_within_0_2_mhz(self):
        for band, earfcn, expected_mhz in AUDIT_16_BANDS:
            info = deck_server.earfcn_info(earfcn)
            self.assertIsNotNone(info, f"Audit band {band} EARFCN {earfcn} returned None")
            self.assertEqual(info["band"], band)
            self.assertLess(abs(info["mhz"] - expected_mhz), 0.2)

    def test_invalid_and_out_of_range_earfcn_return_none(self):
        invalid_inputs = [
            None,
            True,
            False,
            -1,
            -500,
            "",
            "   ",
            "abc",
            "5010.5",
            5010.5,
            {},
            [],
            # Gap / out-of-range integer values
            2650,
            2749,
            3800,
            5009,
            5380,
            5729,
            5850,
            6149,
            6450,
            8039,
            9040,
            9209,
            9660,
            9769,
            9870,
            37749,
            38250,
            38649,
            43590,
            55239,
            56740,
            66435,
            67336,
            68585,
            68936,
            99999,
        ]
        for bad in invalid_inputs:
            self.assertIsNone(deck_server.earfcn_info(bad), f"Expected None for {bad!r}")
            self.assertIsNone(deck_server.earfcn_mhz(bad), f"Expected None for {bad!r}")

    def test_numeric_string_and_integral_float_accepted(self):
        self.assertEqual(deck_server.earfcn_info("5095"), {"band": "B12", "mhz": 737.5})
        self.assertEqual(deck_server.earfcn_info(68761.0), {"band": "B71", "mhz": 634.5})


class TestFieldBundleAndApi(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_field_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_field_db(self.db_path)

        now = time.time()
        conn = sqlite3.connect(self.db_path)
        # Seed 2.4 GHz and 5 GHz Wi-Fi APs with 4 minute buckets each
        wifi_aps = [
            ("aa:bb:cc:dd:ee:01", "CORP-24", 6, 2437, -55),
            ("aa:bb:cc:dd:ee:02", "CORP-5G", 100, 5500, -62),
        ]
        for bssid, ssid, chan, mhz, rssi in wifi_aps:
            conn.execute(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
                (bssid, ssid, chan, mhz, rssi, "WPA2", "TestVendor", now - 600, now),
            )
            for offset in (60, 180, 300, 420):
                conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", ("w:" + bssid, now - offset, rssi))

        # Seed all 23 LTE bands + invalid EARFCN rows across 4 distinct minute buckets
        cell_batch = []
        for idx, (band, lo, hi, _f_low) in enumerate(STANDARD_3GPP_BANDS):
            mid = (lo + hi) // 2
            cell_batch.append({"pci": 100 + idx, "earfcn": mid})
        cell_batch.extend([
            {"pci": 901, "earfcn": 99999},
            {"pci": 902, "earfcn": -5},
            {"pci": 903, "earfcn": "invalid"},
            {"pci": 904, "earfcn": None},
        ])
        for offset in (60, 180, 300, 420):
            conn.execute("INSERT INTO cells VALUES (?,?,?)", (now - offset, "OK", json.dumps(cell_batch)))

        # Seed LTE events including B71 (5-digit EARFCN) and invalid EARFCN
        conn.execute("INSERT INTO events VALUES (?,?,?,?)", (now - 120, "lte", "NEW_CELL", "PCI 122 EARFCN 68761"))
        conn.execute("INSERT INTO events VALUES (?,?,?,?)", (now - 90, "lte", "NEW_CELL", "PCI 999 EARFCN 99999"))
        conn.commit()
        conn.close()

        self.token = "field-test-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_api_field_returns_all_lte_bands_with_metadata_and_preserves_wifi(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/field",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            payload = json.loads(resp.read().decode("utf-8"))

        keys_by_k = {item["k"]: item for item in payload["keys"]}

        # All 23 valid LTE bands must be present with explicit band metadata and accurate MHz
        for idx, (band, lo, hi, f_low) in enumerate(STANDARD_3GPP_BANDS):
            mid = (lo + hi) // 2
            expected_mhz = round(f_low + 0.1 * (mid - lo), 1)
            key = f"L:{100 + idx}:{mid}"
            self.assertIn(key, keys_by_k, f"Missing LTE key {key} ({band})")
            item = keys_by_k[key]
            self.assertEqual(item["kind"], "lte")
            self.assertEqual(item["band"], band)
            self.assertIn(band, item["label"])
            self.assertLess(abs(item["mhz"] - expected_mhz), 0.2)

        # Invalid EARFCN rows must be skipped without crashing
        for bad_pci in (901, 902, 903, 904):
            self.assertFalse(any(k.startswith(f"L:{bad_pci}:") for k in keys_by_k))

        # Wi-Fi 2.4 GHz and 5 GHz emitters must remain intact
        self.assertIn("w:aa:bb:cc:dd:ee:01", keys_by_k)
        self.assertEqual(keys_by_k["w:aa:bb:cc:dd:ee:01"]["mhz"], 2437.0)
        self.assertEqual(keys_by_k["w:aa:bb:cc:dd:ee:01"]["kind"], "wifi")
        self.assertIn("w:aa:bb:cc:dd:ee:02", keys_by_k)
        self.assertEqual(keys_by_k["w:aa:bb:cc:dd:ee:02"]["mhz"], 5500.0)
        self.assertEqual(keys_by_k["w:aa:bb:cc:dd:ee:02"]["kind"], "wifi")

        # Valid LTE event carries band metadata; invalid EARFCN event is skipped
        self.assertEqual(len(payload["evts"]), 1)
        self.assertEqual(payload["evts"][0]["band"], "B71")
        self.assertEqual(payload["evts"][0]["mhz"], 634.5)


class TestFieldProjectionAudit(unittest.TestCase):
    def _extract_field_js(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(
            r"(var F0=.*?)(?=function fY\()",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "Could not locate F0/FSEG/fX/fInv in deck/index.html")
        return m.group(1)

    def test_field_projection_monotonic_invertible_and_100_percent_lte_audit(self):
        js_snippet = self._extract_field_js()
        audit_payload = [
            {"band": b, "earfcn": e, "expected_mhz": mhz, "server_mhz": deck_server.earfcn_mhz(e)}
            for b, e, mhz in AUDIT_16_BANDS
        ]
        all_23_payload = [
            {
                "band": b,
                "earfcn": (lo + hi) // 2,
                "server_mhz": deck_server.earfcn_mhz((lo + hi) // 2),
            }
            for b, lo, hi, _ in STANDARD_3GPP_BANDS
        ]

        node_script = f"""
{js_snippet}
const audit16 = {json.dumps(audit_payload)};
const all23 = {json.dumps(all_23_payload)};

// 1. Check strict monotonicity & < 1px round-trip across 600..5850 MHz
let prevX = -1;
let maxPxErr = 0;
let maxMhzErr = 0;
for (let m = 600; m <= 5850; m += 1) {{
  const x = fX(m);
  if (!(x > prevX)) {{
    throw new Error("Non-monotonic fX at " + m + " MHz: " + x + " <= " + prevX);
  }}
  prevX = x;
  const mBack = fInv(x);
  const xBack = fX(mBack);
  maxMhzErr = Math.max(maxMhzErr, Math.abs(mBack - m));
  maxPxErr = Math.max(maxPxErr, Math.abs(xBack - x));
}}
if (maxPxErr >= 1.0) {{
  throw new Error("Round-trip pixel error >= 1px: " + maxPxErr);
}}

// 2. Audit all 16 common LTE bands (and all 23 supported bands)
let passed16 = 0;
for (const row of audit16) {{
  const m = row.server_mhz;
  if (m === null) throw new Error("Null MHz for " + row.band);
  const x = fX(m);
  if (!(x > 0 && x < FW)) {{
    throw new Error("Clamped coordinate for " + row.band + " (" + m + " MHz): x=" + x);
  }}
  const inv = fInv(x);
  const logErr = Math.abs(Math.log(m) - Math.log(inv));
  if (logErr >= 0.02) {{
    throw new Error("Log round-trip error >= 0.02 for " + row.band + ": " + logErr);
  }}
  if (Math.abs(m - row.expected_mhz) > 0.2) {{
    throw new Error("Freq error > 0.2 MHz for " + row.band);
  }}
  passed16++;
}}

for (const row of all23) {{
  const m = row.server_mhz;
  const x = fX(m);
  if (!(x > 0 && x < FW)) {{
    throw new Error("Clamped coordinate for " + row.band + " (" + m + " MHz): x=" + x);
  }}
  const logErr = Math.abs(Math.log(m) - Math.log(fInv(x)));
  if (logErr >= 0.02) {{
    throw new Error("Log round-trip error >= 0.02 for " + row.band + ": " + logErr);
  }}
}}

// 3. Verify Wi-Fi 2.4 GHz and 5 GHz segments stay in their expected segments
function segName(m) {{
  const x = fX(m);
  const fx = x / FW;
  for (let i = 0; i < FSEG.length; i++) {{
    if (fx >= FSEG[i][2] && fx <= FSEG[i][3]) return FSEG[i][4];
  }}
  return "";
}}
for (const w24 of [2412, 2437, 2462, 2484]) {{
  if (segName(w24) !== "2.4G") throw new Error("Wi-Fi 2.4G misplaced: " + w24);
}}
for (const w5 of [5180, 5500, 5785, 5885]) {{
  if (segName(w5) !== "5G") throw new Error("Wi-Fi 5G misplaced: " + w5);
}}

console.log(JSON.stringify({{passed16, total16: audit16.length, maxPxErr, maxMhzErr}}));
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node.js FIELD projection audit failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}",
        )
        result = json.loads(proc.stdout.strip())
        self.assertEqual(result["passed16"], 16)
        self.assertLess(result["maxPxErr"], 1.0)


if __name__ == "__main__":
    unittest.main()
