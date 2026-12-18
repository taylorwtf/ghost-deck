"""Regression tests for 24-hour Spectrum Field RSSI encoding, LTE EARFCN mapping,
event toggle rebuild, Time Machine rAF guard, and Chrome 56 ES5 compatibility.
"""

import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


def _create_field_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v INT)")
    conn.execute("CREATE TABLE cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE events (ts REAL, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE watch (key TEXT PRIMARY KEY)")
    conn.commit()
    return conn


class TestEarfcnMhz(unittest.TestCase):
    """3GPP TS 36.101 Table 5.7.3-1 downlink EARFCN -> MHz accuracy across 14 bands."""

    # (band_name, lo, hi, f_low_mhz)
    BANDS = (
        ("B2", 600, 1199, 1930.0),
        ("B3", 1200, 1949, 1805.0),
        ("B4", 1950, 2399, 2110.0),
        ("B5", 2400, 2649, 869.0),
        ("B7", 2750, 3449, 2620.0),
        ("B12", 5010, 5179, 729.0),
        ("B13", 5180, 5279, 746.0),
        ("B17", 5730, 5849, 734.0),
        ("B25", 8040, 8689, 1930.0),
        ("B26", 8690, 9039, 859.0),
        ("B30", 9770, 9869, 2350.0),
        ("B41", 39650, 41589, 2496.0),
        ("B66", 66436, 67335, 2110.0),
        ("B71", 68586, 68935, 617.0),
    )

    def test_all_14_bands_boundaries_and_midpoints(self):
        for name, lo, hi, f_low in self.BANDS:
            mid = (lo + hi) // 2
            for earfcn in (lo, mid, hi):
                expected = round(f_low + 0.1 * (earfcn - lo), 1)
                actual = deck_server.earfcn_mhz(earfcn)
                self.assertEqual(
                    actual,
                    expected,
                    f"{name} EARFCN {earfcn}: expected {expected} MHz, got {actual}",
                )

    def test_out_of_range_and_invalid_inputs_return_none(self):
        invalid = [
            -1,
            0,
            599,
            2650,
            2749,
            3450,
            5009,
            5280,
            9769,
            9870,
            39649,
            41590,
            66435,
            67336,
            68585,
            68936,
            999999,
            None,
            True,
            False,
            "1950",
            "bad",
            1950.5,
            [],
            {},
        ]
        for val in invalid:
            self.assertIsNone(
                deck_server.earfcn_mhz(val),
                f"Expected None for invalid/out-of-range EARFCN {val!r}",
            )


class TestFieldBundleRssiAndLte(unittest.TestCase):
    """End-to-end field_bundle() tests for RSSI round-trip and LTE cell inclusion."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_field_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        deck_server.RFDB = self.orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_rssi_round_trip_minus_110_to_minus_30_including_minus_94(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        # Use a fixed minute grid safely inside the 1440-minute window.
        bssid = "aa:bb:cc:dd:ee:94"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid, "SentinelCheckAP", 6, 2437, -94, "WPA2", "Test", now - 7200, now),
        )
        rssi_values = list(range(-110, -29))  # -110..-30 inclusive (81 values)
        # Place each RSSI value in its own minute bucket, leaving gaps for sentinel checks.
        base_ts = now - 60 * 300
        for idx, rssi in enumerate(rssi_values):
            ts = base_ts + idx * 120  # every 2 minutes -> odd minutes remain missing
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                ("w:" + bssid, ts, rssi),
            )
        # Extreme outliers to verify clamping into ASCII 33..126 (never ASCII 32).
        bssid_ext = "aa:bb:cc:dd:ee:ff"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid_ext, "OutlierAP", 36, 5180, -40, "WPA2", "Test", now - 7200, now),
        )
        for idx, rssi in enumerate((-200, -150, -94, 0, 20)):
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                ("w:" + bssid_ext, base_ts + idx * 60, rssi),
            )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        self.assertIn("w:" + bssid, by_key)
        row = by_key["w:" + bssid]["row"]
        self.assertEqual(len(row), 1440)

        # Missing minutes must be encoded as space (ASCII 32), never '.'.
        self.assertIn(" ", row)
        decoded = [ord(ch) - 143 for ch in row if ord(ch) != 32]
        self.assertEqual(
            len(decoded),
            len(rssi_values),
            "All 81 RSSI samples (-110..-30 dBm including -94) must be preserved",
        )
        self.assertEqual(sorted(decoded), rssi_values)
        self.assertIn(-94, decoded)
        # Specifically verify -94 dBm encodes to ASCII 49 ('1'), not ASCII 32 or 46.
        self.assertEqual(chr(-94 + 143), "1")
        self.assertIn("1", row)

        # Outlier clamping check: all encoded valid samples stay in ASCII 33..126.
        ext_row = by_key["w:" + bssid_ext]["row"]
        ext_codes = [ord(ch) for ch in ext_row if ord(ch) != 32]
        self.assertEqual(len(ext_codes), 5)
        for code in ext_codes:
            self.assertGreaterEqual(code, 33)
            self.assertLessEqual(code, 126)
        self.assertEqual(ext_codes[0], 33)  # -200 clamped to 33
        self.assertEqual(ext_codes[-1], 126)  # +20 clamped to 126

    def test_field_bundle_includes_all_lte_bands_and_skips_unknown(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        cells_payload = [
            {"pci": 10, "earfcn": 68636},  # Band 71 -> 622.0 MHz
            {"pci": 12, "earfcn": 5110},   # Band 12 -> 739.0 MHz
            {"pci": 20, "earfcn": 900},    # Band 2  -> 1960.0 MHz
            {"pci": 41, "earfcn": 40620},  # Band 41 -> 2593.0 MHz
            {"pci": 66, "earfcn": 66786},  # Band 66 -> 2145.0 MHz
            {"pci": 99, "earfcn": 99999},  # Unknown -> skipped
            {"pci": 98, "earfcn": "bad"},  # Non-int -> skipped without raising
        ]
        for step in range(4):
            conn.execute(
                "INSERT INTO cells VALUES (?,?,?)",
                (now - (step + 1) * 120, "READY", json.dumps(cells_payload)),
            )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        by_key = {item["k"]: item for item in bundle["keys"]}
        expected = {
            "L:10:68636": 622.0,
            "L:12:5110": 739.0,
            "L:20:900": 1960.0,
            "L:41:40620": 2593.0,
            "L:66:66786": 2145.0,
        }
        for key, mhz in expected.items():
            self.assertIn(key, by_key)
            self.assertEqual(by_key[key]["kind"], "lte")
            self.assertAlmostEqual(by_key[key]["mhz"], mhz, places=1)
        self.assertNotIn("L:99:99999", by_key)
        self.assertNotIn("L:98:bad", by_key)


class TestIndexHtmlSpectrumField(unittest.TestCase):
    """Static and ES5 checks for Spectrum Field & Time Machine fixes in deck/index.html."""

    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        start = cls.html.index("/* ===== SPECTRUM FIELD ===== */")
        end = cls.html.index("/* WTF OS 1.0", start)
        cls.field_js = cls.html[start:end]
        tm_start = cls.html.index("function tmSet(")
        tm_end = cls.html.index("function tmLive(", tm_start)
        cls.tm_js = cls.html[tm_start:tm_end]

    def test_rssi_sentinel_is_ascii_32_and_offset_is_143(self):
        self.assertNotIn("charCodeAt(mi)!==46", self.field_js)
        self.assertNotIn("charCodeAt(z)!==46", self.field_js)
        self.assertNotIn("cc===46", self.field_js)
        self.assertNotIn("charCodeAt(mi+1)===46", self.field_js)
        self.assertNotIn("charCodeAt(qq)!==46", self.field_js)
        self.assertNotIn("v=cc-140", self.field_js)

        self.assertIn("charCodeAt(mi)!==32", self.field_js)
        self.assertIn("charCodeAt(z)!==32", self.field_js)
        self.assertIn("cc===32", self.field_js)
        self.assertIn("charCodeAt(mi+1)===32", self.field_js)
        self.assertIn("charCodeAt(qq)!==32", self.field_js)
        self.assertIn("v=cc-143", self.field_js)

    def test_fseg_covers_sub_2400_lte_contiguously_and_uses_fseg_length(self):
        m = re.search(r"var FSEG=(\[\[.*?\]\]);", self.field_js)
        self.assertIsNotNone(m, "FSEG definition not found")
        fseg = json.loads(m.group(1))
        self.assertEqual(fseg[0], [600, 2380, 0, 0.24])
        self.assertEqual(fseg[0][2], 0)
        self.assertAlmostEqual(fseg[-1][3], 1.0)
        for prev, cur in itertools.pairwise(fseg):
            self.assertEqual(prev[1], cur[0], "FSEG MHz ranges must be contiguous")
            self.assertAlmostEqual(prev[3], cur[2], msg="FSEG x-fractions must be contiguous")
            self.assertLess(cur[0], cur[1])
            self.assertLess(cur[2], cur[3])

        self.assertIn("i<FSEG.length", self.field_js)
        self.assertIn("m<FSEG[0][0]?0:FW", self.field_js)
        # Verify LTE ticks exist in FT below 2400 MHz.
        ft_match = re.search(r"var FT=\[([^\]]+)\];", self.field_js)
        self.assertIsNotNone(ft_match, "FT tick array not found")
        ticks = [int(tok.strip()) for tok in ft_match.group(1).split(",")]
        self.assertTrue(any(t < 1000 for t in ticks), "Expected low-band LTE ticks in FT")
        self.assertTrue(any(1700 <= t < 2380 for t in ticks), "Expected mid-band LTE ticks in FT")

    def test_evt_toggle_rebuilds_field(self):
        self.assertRegex(
            self.field_js,
            r'if\(k==="wifi"\|\|k==="lte"\|\|k==="evt"\)buildField\(\);',
        )

    def test_tmset_calls_start_field_loop(self):
        self.assertIn("startFieldLoop()", self.tm_js)
        self.assertNotIn("fieldLoop()", self.tm_js)

    def test_chrome_56_strict_es5_syntax(self):
        combined = self.tm_js + "\n" + self.field_js
        # Disallow ES6+ constructs in edited blocks.
        es6_patterns = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async keyword"),
            (r"\bawait\b", "await keyword"),
        ]
        for pattern, label in es6_patterns:
            self.assertIsNone(
                re.search(pattern, combined),
                f"Non-ES5 construct ({label}) found in Spectrum Field / tmSet JS",
            )


if __name__ == "__main__":
    unittest.main()
