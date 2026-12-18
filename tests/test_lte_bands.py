#!/usr/bin/env python3
"""Unit and integration tests for canonical 3GPP TS 36.101 LTE band lookups."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_bands  # noqa: E402
import modem_log  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gnss "
        "(ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ring_manifest "
        "(path TEXT, size INT, sha TEXT, ts REAL)"
    )
    conn.commit()
    conn.close()


class TestLteBandsTable(unittest.TestCase):
    def test_table_ranges_strictly_monotonic_and_disjoint(self):
        prev_high = -1
        for spec in lte_bands.BAND_TABLE:
            self.assertGreater(spec.dl_low, prev_high, f"Overlap at {spec.band}")
            self.assertGreaterEqual(spec.dl_high, spec.dl_low)
            prev_high = spec.dl_high

    def test_required_bands_present(self):
        bands = {spec.band for spec in lte_bands.BAND_TABLE}
        expected = (
            {f"B{n}" for n in range(1, 15)}
            | {f"B{n}" for n in range(17, 49)}
            | {"B66", "B71"}
        )
        self.assertEqual(bands, expected)

    def test_live_earfcn_2000_resolves_to_band_4(self):
        info = lte_bands.lookup_earfcn(2000)
        self.assertEqual(
            info,
            {"band": "B4", "dl_mhz": 2115.0, "ul_mhz": 1715.0, "duplex": "FDD"},
        )
        self.assertEqual(lte_bands.band_of(2000), "B4")
        self.assertEqual(lte_bands.dl_mhz_of(2000), 2115.0)
        self.assertEqual(lte_bands.ul_mhz_of(2000), 1715.0)
        self.assertEqual(lte_bands.duplex_of(2000), "FDD")

    def test_all_band_lower_and_upper_bounds(self):
        for spec in lte_bands.BAND_TABLE:
            lo = lte_bands.lookup_earfcn(spec.dl_low)
            hi = lte_bands.lookup_earfcn(spec.dl_high)
            self.assertIsNotNone(lo, f"Lower bound failed for {spec.band}")
            self.assertIsNotNone(hi, f"Upper bound failed for {spec.band}")
            self.assertEqual(lo["band"], spec.band)
            self.assertEqual(hi["band"], spec.band)
            self.assertEqual(lo["dl_mhz"], round(spec.f_dl_low, 1))
            expected_hi_dl = round(spec.f_dl_low + 0.1 * (spec.dl_high - spec.dl_low), 1)
            self.assertEqual(hi["dl_mhz"], expected_hi_dl)

    def test_fdd_normal_duplex_spot_checks(self):
        cases = [
            # (earfcn, band, dl_mhz, ul_mhz)
            (0, "B1", 2110.0, 1920.0),
            (599, "B1", 2169.9, 1979.9),
            (600, "B2", 1930.0, 1850.0),
            (1199, "B2", 1989.9, 1909.9),
            (1200, "B3", 1805.0, 1710.0),
            (1949, "B3", 1879.9, 1784.9),
            (1950, "B4", 2110.0, 1710.0),
            (2399, "B4", 2154.9, 1754.9),
            (2400, "B5", 869.0, 824.0),
            (2750, "B7", 2620.0, 2500.0),
            (3449, "B7", 2689.9, 2569.9),
            (3450, "B8", 925.0, 880.0),
            (5010, "B12", 729.0, 699.0),
            (5730, "B17", 734.0, 704.0),
            (8040, "B25", 1930.0, 1850.0),
            (9210, "B28", 758.0, 703.0),
            (9770, "B30", 2350.0, 2305.0),
            (9870, "B31", 462.5, 452.5),
        ]
        for earfcn, band, dl_mhz, ul_mhz in cases:
            with self.subTest(earfcn=earfcn, band=band):
                self.assertEqual(
                    lte_bands.lookup_earfcn(earfcn),
                    {"band": band, "dl_mhz": dl_mhz, "ul_mhz": ul_mhz, "duplex": "FDD"},
                )

    def test_inverted_duplex_bands(self):
        cases = [
            # B13: DL 746-756, UL 777-787 (+31 MHz)
            (5180, "B13", 746.0, 777.0),
            (5230, "B13", 751.0, 782.0),
            (5279, "B13", 755.9, 786.9),
            # B14: DL 758-768, UL 788-798 (+30 MHz)
            (5280, "B14", 758.0, 788.0),
            (5379, "B14", 767.9, 797.9),
            # B20: DL 791-821, UL 832-862 (+41 MHz)
            (6150, "B20", 791.0, 832.0),
            (6300, "B20", 806.0, 847.0),
            (6449, "B20", 820.9, 861.9),
            # B24: DL 1525-1559, UL 1626.5-1660.5 (+101.5 MHz)
            (7700, "B24", 1525.0, 1626.5),
            (8039, "B24", 1558.9, 1660.4),
            # B71: DL 617-652, UL 663-698 (+46 MHz)
            (68586, "B71", 617.0, 663.0),
            (68761, "B71", 634.5, 680.5),
            (68935, "B71", 651.9, 697.9),
        ]
        for earfcn, band, dl_mhz, ul_mhz in cases:
            with self.subTest(earfcn=earfcn, band=band):
                info = lte_bands.lookup_earfcn(earfcn)
                self.assertEqual(
                    info,
                    {"band": band, "dl_mhz": dl_mhz, "ul_mhz": ul_mhz, "duplex": "FDD"},
                )
                self.assertGreater(info["ul_mhz"], info["dl_mhz"])

    def test_tdd_bands_uplink_equals_downlink(self):
        tdd_cases = [
            (36000, "B33", 1900.0),
            (36199, "B33", 1919.9),
            (37750, "B38", 2570.0),
            (38249, "B38", 2619.9),
            (38650, "B40", 2300.0),
            (39650, "B41", 2496.0),
            (40620, "B41", 2593.0),
            (41589, "B41", 2689.9),
            (41590, "B42", 3400.0),
            (43590, "B43", 3600.0),
            (46790, "B46", 5150.0),
            (54540, "B47", 5855.0),
            (55240, "B48", 3550.0),
            (56739, "B48", 3699.9),
        ]
        for earfcn, band, mhz in tdd_cases:
            with self.subTest(earfcn=earfcn, band=band):
                info = lte_bands.lookup_earfcn(earfcn)
                self.assertEqual(
                    info,
                    {"band": band, "dl_mhz": mhz, "ul_mhz": mhz, "duplex": "TDD"},
                )

    def test_sdl_bands_and_b66_upper_sdl_channels(self):
        # B29 and B32 are SDL-only
        self.assertEqual(
            lte_bands.lookup_earfcn(9660),
            {"band": "B29", "dl_mhz": 717.0, "ul_mhz": None, "duplex": "SDL"},
        )
        self.assertEqual(
            lte_bands.lookup_earfcn(9769),
            {"band": "B29", "dl_mhz": 727.9, "ul_mhz": None, "duplex": "SDL"},
        )
        self.assertEqual(
            lte_bands.lookup_earfcn(9920),
            {"band": "B32", "dl_mhz": 1452.0, "ul_mhz": None, "duplex": "SDL"},
        )
        # B66 lower paired portion (66436..67135)
        self.assertEqual(
            lte_bands.lookup_earfcn(66436),
            {"band": "B66", "dl_mhz": 2110.0, "ul_mhz": 1710.0, "duplex": "FDD"},
        )
        self.assertEqual(
            lte_bands.lookup_earfcn(67135),
            {"band": "B66", "dl_mhz": 2179.9, "ul_mhz": 1779.9, "duplex": "FDD"},
        )
        # B66 upper SDL-only portion (67136..67335)
        self.assertEqual(
            lte_bands.lookup_earfcn(67136),
            {"band": "B66", "dl_mhz": 2180.0, "ul_mhz": None, "duplex": "SDL"},
        )
        self.assertEqual(
            lte_bands.lookup_earfcn(67335),
            {"band": "B66", "dl_mhz": 2199.9, "ul_mhz": None, "duplex": "SDL"},
        )

    def test_invalid_and_out_of_range_inputs(self):
        invalid_values = [
            None,
            "",
            "   ",
            "abc",
            "2000.5",
            True,
            False,
            -1,
            -2000,
            4950,   # gap between B11 and B12
            5009,   # below B12
            5380,   # gap between B14 and B17
            7400,   # gap between B22 and B23
            10360,  # gap between B32 and B33
            35999,  # just below B33
            56740,  # just above B48
            66435,  # just below B66
            67336,  # just above B66
            68585,  # just below B71
            68936,  # just above B71
            999999,
            float("nan"),
            float("inf"),
            2000.5,
            [],
            {},
        ]
        for val in invalid_values:
            with self.subTest(val=val):
                self.assertIsNone(lte_bands.lookup_earfcn(val))
                self.assertIsNone(lte_bands.band_of(val))
                self.assertIsNone(lte_bands.dl_mhz_of(val))
                self.assertIsNone(lte_bands.ul_mhz_of(val))
                self.assertIsNone(lte_bands.duplex_of(val))

    def test_numeric_string_and_integral_float_inputs(self):
        self.assertEqual(lte_bands.band_of("2000"), "B4")
        self.assertEqual(lte_bands.dl_mhz_of(" 2000 "), 2115.0)
        self.assertEqual(lte_bands.ul_mhz_of(2000.0), 1715.0)


class TestConsumersIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.orig_rfdb = deck_server.RFDB
        self.orig_sent = deck_server.SENT
        self.orig_ring = deck_server.RING_DIR
        self.orig_usb_ring = deck_server.USB_RING
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.tmpdir
        deck_server.RING_DIR = os.path.join(self.tmpdir, "ring")
        deck_server.USB_RING = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(deck_server.RING_DIR, exist_ok=True)
        os.makedirs(deck_server.USB_RING, exist_ok=True)

    def tearDown(self):
        deck_server.RFDB = self.orig_rfdb
        deck_server.SENT = self.orig_sent
        deck_server.RING_DIR = self.orig_ring
        deck_server.USB_RING = self.orig_usb_ring
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_modem_log_uses_lte_bands_without_local_table(self):
        self.assertIs(modem_log.lte_bands, lte_bands)
        self.assertFalse(hasattr(modem_log, "BAND_TABLE"))
        self.assertFalse(hasattr(modem_log, "band_of"))
        self.assertFalse(hasattr(modem_log, "mhz_of"))

    def test_deck_server_earfcn_mhz_uses_lte_bands(self):
        self.assertEqual(deck_server.earfcn_mhz(2000), 2115.0)
        self.assertEqual(deck_server.earfcn_mhz(5230), 751.0)
        self.assertEqual(deck_server.earfcn_mhz(40620), 2593.0)
        self.assertEqual(deck_server.earfcn_mhz(68761), 634.5)
        self.assertIsNone(deck_server.earfcn_mhz(99999))

    def test_s2_bundle_enriches_lte_cells_additively(self):
        state_data = {
            "lte": "DIAG_LIVE_VIA_USB",
            "lte_cells": [
                {"pci": 101, "earfcn": 2000, "src": "diag"},
                {"pci": 202, "earfcn": 5230, "src": "diag"},
                {"pci": 303, "earfcn": 67200, "src": "diag"},
                {"pci": 404, "earfcn": 99999, "src": "diag"},
            ],
        }
        with open(os.path.join(self.tmpdir, "deck_state.json"), "w") as fh:
            json.dump(state_data, fh)
        with open(os.path.join(self.tmpdir, "decoded_cells.json"), "w") as fh:
            json.dump([{"pci": 505, "earfcn": 40620, "src": "diag"}], fh)

        bundle = deck_server.s2_bundle()
        by_pci = {c["pci"]: c for c in bundle["state"]["lte_cells"]}

        self.assertEqual(by_pci[101]["band"], "B4")
        self.assertEqual(by_pci[101]["dl_mhz"], 2115.0)
        self.assertEqual(by_pci[101]["ul_mhz"], 1715.0)
        self.assertEqual(by_pci[101]["src"], "diag")

        self.assertEqual(by_pci[202]["band"], "B13")
        self.assertEqual(by_pci[202]["dl_mhz"], 751.0)
        self.assertEqual(by_pci[202]["ul_mhz"], 782.0)

        self.assertEqual(by_pci[303]["band"], "B66")
        self.assertEqual(by_pci[303]["dl_mhz"], 2186.4)
        self.assertIsNone(by_pci[303]["ul_mhz"])

        self.assertIsNone(by_pci[404]["band"])
        self.assertIsNone(by_pci[404]["dl_mhz"])
        self.assertIsNone(by_pci[404]["ul_mhz"])

        self.assertEqual(by_pci[505]["band"], "B41")
        self.assertEqual(by_pci[505]["dl_mhz"], 2593.0)
        self.assertEqual(by_pci[505]["ul_mhz"], 2593.0)

    def test_field_bundle_plots_all_supported_bands_accurately(self):
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        sample_cells = [
            {"pci": 10, "earfcn": 2000},   # B4: 2115.0 MHz
            {"pci": 11, "earfcn": 100},    # B1: 2120.0 MHz (previously dropped)
            {"pci": 12, "earfcn": 5230},   # B13: 751.0 MHz (previously dropped)
            {"pci": 13, "earfcn": 40620},  # B41: 2593.0 MHz (previously dropped)
            {"pci": 14, "earfcn": 66436},  # B66: 2110.0 MHz (previously dropped)
            {"pci": 15, "earfcn": 68586},  # B71: 617.0 MHz (previously dropped)
        ]
        # field_bundle requires >= 3 distinct minute buckets per key
        for offset_min in (10, 8, 6):
            conn.execute(
                "INSERT INTO cells VALUES (?, ?, ?)",
                (now - offset_min * 60, "ABSENT", json.dumps(sample_cells)),
            )
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?)",
            (now - 120, "rf_watchdog", "NEW_CELL", "pci=10 earfcn=2000"),
        )
        conn.commit()
        conn.close()

        fb = deck_server.field_bundle()
        keys_by_k = {item["k"]: item for item in fb["keys"]}
        expected_mhz = {
            "L:10:2000": 2115.0,
            "L:11:100": 2120.0,
            "L:12:5230": 751.0,
            "L:13:40620": 2593.0,
            "L:14:66436": 2110.0,
            "L:15:68586": 617.0,
        }
        for k, mhz in expected_mhz.items():
            self.assertIn(k, keys_by_k, f"Cell {k} was dropped from field_bundle")
            self.assertEqual(keys_by_k[k]["mhz"], mhz)

        self.assertTrue(
            any(e["rule"] == "NEW_CELL" and e["mhz"] == 2115.0 for e in fb["evts"]),
            f"Expected NEW_CELL event at 2115.0 MHz, got {fb['evts']}",
        )

    def test_index_html_fallback_parity_with_python_table(self):
        if shutil.which("node") is None:
            self.skipTest("node not installed")
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        m = re.search(
            r"(var LTE_BANDS=\[[\s\S]*?)\nfunction normContacts\(\)",
            html_src,
        )
        self.assertIsNotNone(m, "Could not locate LTE_BANDS/cellBandInfo in index.html")
        js_snippet = m.group(1)

        # Build test vectors from Python's canonical table
        vectors = []
        for spec in lte_bands.BAND_TABLE:
            for e in (spec.dl_low, spec.dl_high):
                vectors.append((e, lte_bands.lookup_earfcn(e)))
        for e in (2000, 67135, 67136, 5230, 68761, 40620, 99999, -1, None, "abc"):
            vectors.append((e, lte_bands.lookup_earfcn(e)))

        js_driver = (
            js_snippet
            + "\nconst vectors = "
            + json.dumps(vectors)
            + ";\n"
            + """
for (var i = 0; i < vectors.length; i++) {
  var e = vectors[i][0], exp = vectors[i][1];
  var bd = bandOf(e);
  var fr = bandFreq(bd, e);
  if (exp === null) {
    if (bd !== "?" || fr !== null) {
      throw new Error("Mismatch for invalid " + e + ": " + bd + " " + JSON.stringify(fr));
    }
  } else {
    if (bd !== exp.band) {
      throw new Error("Band mismatch for " + e + ": got " + bd + " want " + exp.band);
    }
    if (!fr || Number(fr.dl) !== exp.dl_mhz) {
      throw new Error("DL mismatch for " + e + ": got " + JSON.stringify(fr) + " want " + exp.dl_mhz);
    }
    var gotUl = fr.ul === null ? null : Number(fr.ul);
    if (gotUl !== exp.ul_mhz) {
      throw new Error("UL mismatch for " + e + ": got " + gotUl + " want " + exp.ul_mhz);
    }
  }
}
// Verify server-supplied fields take precedence over fallback
var srv = cellBandInfo({earfcn: 99999, band: "B99", dl_mhz: 3500.5, ul_mhz: 3400.5});
if (srv.band !== "B99" || srv.dl !== 3500.5 || srv.ul !== 3400.5 || srv.freqStr !== "3500.5/3400.5 MHz") {
  throw new Error("Server precedence failed: " + JSON.stringify(srv));
}
// Verify SDL server payload does not render null
var sdl = cellBandInfo({earfcn: 67200, band: "B66", dl_mhz: 2186.4, ul_mhz: null});
if (sdl.freqStr !== "2186.4 MHz") {
  throw new Error("SDL formatting failed: " + JSON.stringify(sdl));
}
console.log("JS_PARITY_OK");
"""
        )
        proc = subprocess.run(
            ["node", "-e", js_driver],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node JS parity check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}",
        )
        self.assertIn("JS_PARITY_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
