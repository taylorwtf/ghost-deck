"""Regression, static, and Playwright tests for 24-hour Spectrum Field fixes:
RSSI encoding/sentinel, 3GPP LTE EARFCN mapping, sub-2.4 GHz axis, event toggle
rebuild, Time Machine rAF guard, 1:1 canvas sizing, and Chrome 56 ES5 syntax.
"""

import functools
import http.server
import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False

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


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _make_mock_field():
    now = int(time.time())
    mins = 1440
    # Active streaks across recent and mid-window minutes:
    # ' ' = ASCII 32 = no sample, chr(-94 + 143) = '1' (-94 dBm), chr(-60 + 143) = 'S'
    row_lte_746 = " " * 1000 + "S" * 440
    row_lte_1805 = " " * 600 + "Y" * 840
    row_lte_1930 = " " * 900 + "U" * 540
    row_wifi_2437 = " " * 200 + "1" * 1240  # -94 dBm sentinel regression check
    row_wifi_5180 = " " * 500 + "W" * 940
    return {
        "t0": now - mins * 60,
        "t1": now,
        "mins": mins,
        "keys": [
            {
                "k": "c:101",
                "kind": "lte",
                "mhz": 746.0,
                "label": "PCI 101 B13",
                "row": row_lte_746,
            },
            {
                "k": "c:202",
                "kind": "lte",
                "mhz": 1805.0,
                "label": "PCI 202 B3",
                "row": row_lte_1805,
            },
            {
                "k": "c:303",
                "kind": "lte",
                "mhz": 1930.0,
                "label": "PCI 303 B2",
                "row": row_lte_1930,
            },
            {
                "k": "w:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "HOME-2G",
                "row": row_wifi_2437,
            },
            {
                "k": "w:aa:bb:cc:dd:ee:02",
                "kind": "wifi",
                "mhz": 5180.0,
                "label": "OFFICE-5G",
                "row": row_wifi_5180,
            },
        ],
        "evts": [
            # Static event (5 hours ago — outside 20-min animated pulse window)
            {"t": now - 300 * 60, "mhz": 2462.0, "kind": "deauth"},
            # Recent event (5 minutes ago — both static FIMG marker + animated ring)
            {"t": now - 5 * 60, "mhz": 1805.0, "kind": "sib_change"},
        ],
        "watch": ["c:202"],
    }


def _make_mock_field_prov():
    return {
        "fix_n": 0,
        "streak": 42,
        "nofix_n": 120,
        "last_fix_ts": None,
        "ring_n": 8,
        "talk_n": 3,
        "alerts_n": 5,
    }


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
            2650,
            2749,
            3800,
            5009,
            5380,
            9769,
            9870,
            39649,
            45590,
            56740,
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
            {"pci": 12, "earfcn": 5110},  # Band 12 -> 739.0 MHz
            {"pci": 20, "earfcn": 900},  # Band 2  -> 1960.0 MHz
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

    def test_field_bundle_missing_rfdb_returns_empty_bundle(self):
        deck_server.RFDB = os.path.join(self.tmpdir, "missing_rf.db")
        bundle = deck_server.field_bundle()
        self.assertEqual(bundle["keys"], [])
        self.assertEqual(bundle["evts"], [])
        self.assertEqual(bundle["watch"], [])
        self.assertEqual(bundle["mins"], 1440)
        self.assertLess(bundle["t0"], bundle["t1"])

    def test_field_bundle_projects_all_7_lte_event_formats_and_wifi_controls(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        bssid1 = "aa:bb:cc:dd:ee:11"
        bssid2 = "aa:bb:cc:dd:ee:22"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid1, "WifiCtrl1", 6, 2437, -55, "WPA2", "Test", now - 3600, now),
        )
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid2, "WifiCtrl2", 36, 5180, -60, "WPA2", "Test", now - 3600, now),
        )
        # Single active cell (PCI 101 @ EARFCN 5180 -> 746.0 MHz) so legacy MIB JSON
        # without earfcn/pci and legacy PCI-only rows resolve unambiguously.
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 300, "READY", json.dumps([{"pci": 101, "earfcn": 5180}])),
        )
        # Space timestamps >180s apart so dedup keeps every distinct format under test.
        base_t = now - 5000
        events_to_insert = [
            # 2 Wi-Fi control events
            (base_t + 0, "NEW_BSSID", bssid1),
            (base_t + 300, "WATCHLIST_SEEN", "w:" + bssid2),
            # 7 LTE event formats:
            # 1. NEW_CELL enriched canonical L:<pci>:<earfcn> (EARFCN 1950 -> 2110.0 MHz, not in cells)
            (base_t + 600, "NEW_CELL", "L:202:1950"),
            # 2. NEW_CELL legacy <pci>:<tac> (PCI 101 -> 746.0 MHz via cells)
            (base_t + 900, "NEW_CELL", "101:4096"),
            # 3. NEW_CELL legacy <pci>:? (PCI 101 -> 746.0 MHz via cells)
            (base_t + 1200, "NEW_CELL", "101:?"),
            # 4. CELL_RECONFIG enriched JSON carrying earfcn + part_earfcn
            (
                base_t + 1500,
                "CELL_RECONFIG",
                json.dumps(
                    {
                        "dl_bw": "n50",
                        "phich": "oneSixth",
                        "sched_br": 0,
                        "siunchanged": None,
                        "part_earfcn": "2",
                        "pci": 202,
                        "earfcn": 900,  # Band 2 -> 1960.0 MHz
                    }
                ),
            ),
            # 5. CELL_RECONFIG legacy mib_facts JSON (no earfcn/pci, single active cell -> 746.0 MHz)
            (
                base_t + 1800,
                "CELL_RECONFIG",
                json.dumps(
                    {
                        "dl_bw": "n100",
                        "phich": "half",
                        "sched_br": 0,
                        "siunchanged": None,
                        "part_earfcn": "3",
                    }
                ),
            ),
            # 6. WATCHLIST_SEEN canonical L:<pci>:<earfcn> (EARFCN 66786 -> 2145.0 MHz)
            (base_t + 2100, "WATCHLIST_SEEN", "L:303:66786"),
            # 7. WATCHLIST_SEEN legacy c:<pci> (PCI 101 -> 746.0 MHz via cells)
            (base_t + 2400, "WATCHLIST_SEEN", "c:101"),
        ]
        for ts, kind, data in events_to_insert:
            conn.execute("INSERT INTO events VALUES (?,?,?)", (ts, kind, data))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        evts = bundle["evts"]
        self.assertEqual(len(evts), 9, f"Expected 9 projected events (2 Wi-Fi + 7 LTE), got {evts}")
        projected = [(e["rule"], e["mhz"]) for e in evts]
        self.assertEqual(
            projected,
            [
                ("NEW_BSSID", 2437.0),
                ("WATCHLIST_SEEN", 5180.0),
                ("NEW_CELL", 2110.0),
                ("NEW_CELL", 746.0),
                ("NEW_CELL", 746.0),
                ("CELL_RECONFIG", 1960.0),
                ("CELL_RECONFIG", 746.0),
                ("WATCHLIST_SEEN", 2145.0),
                ("WATCHLIST_SEEN", 746.0),
            ],
        )

    def test_field_bundle_rejects_invalid_earfcn_part_earfcn_and_ambiguous_legacy_rows(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        # PCI 101 seen on two different carriers (746.0 MHz and 2110.0 MHz) -> ambiguous!
        # PCI 202 seen on a single carrier (1960.0 MHz) -> unambiguous.
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (
                now - 300,
                "READY",
                json.dumps(
                    [
                        {"pci": 101, "earfcn": 5180},
                        {"pci": 101, "earfcn": 1950},
                        {"pci": 202, "earfcn": 900},
                    ]
                ),
            ),
        )
        base_t = now - 4000
        events_to_insert = [
            # Invalid/out-of-band EARFCN in canonical token -> must be rejected, not fall back to PCI
            (base_t + 0, "NEW_CELL", "L:202:99999"),
            (base_t + 300, "NEW_CELL", "L:202:3800"),
            # Ambiguous multi-carrier PCI 101 in legacy formats -> must be skipped
            (base_t + 600, "NEW_CELL", "101:4096"),
            (base_t + 900, "NEW_CELL", "101:?"),
            (base_t + 1200, "WATCHLIST_SEEN", "c:101"),
            # Unknown PCI 999 -> must be skipped
            (base_t + 1500, "NEW_CELL", "999:1234"),
            (base_t + 1800, "WATCHLIST_SEEN", "c:999"),
            # Legacy MIB JSON with multiple active cell frequencies & band-like part_earfcn -> must be skipped
            (
                base_t + 2100,
                "CELL_RECONFIG",
                json.dumps({"dl_bw": "n50", "phich": "half", "part_earfcn": "1950"}),
            ),
            # Enriched CELL_RECONFIG JSON with invalid earfcn -> must be rejected
            (
                base_t + 2400,
                "CELL_RECONFIG",
                json.dumps({"dl_bw": "n50", "part_earfcn": "2", "pci": 202, "earfcn": 99999}),
            ),
            # Non-JSON text with part_earfcn must not match earfcn regex
            (base_t + 2700, "CELL_RECONFIG", "part_earfcn=1950"),
            # Unambiguous PCI 202 legacy & direct canonical PCI 101 MUST survive
            (base_t + 3000, "NEW_CELL", "202:555"),
            (base_t + 3300, "WATCHLIST_SEEN", "L:101:5180"),
        ]
        for ts, kind, data in events_to_insert:
            conn.execute("INSERT INTO events VALUES (?,?,?)", (ts, kind, data))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        projected = [(e["rule"], e["mhz"]) for e in bundle["evts"]]
        self.assertEqual(
            projected,
            [
                ("NEW_CELL", 1960.0),
                ("WATCHLIST_SEEN", 746.0),
            ],
        )

    def test_field_bundle_deduplicates_synthesized_and_watchdog_cell_reconfig_within_180s(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        t_base = now - 600
        # Two cells snapshots with changing MIB -> synthesizes CELL_RECONFIG at t_base + 60 on 2110.0 MHz
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (
                t_base,
                "READY",
                json.dumps([{"pci": 101, "earfcn": 1950, "mib": {"dl_bw": "n50", "phich": "half"}}]),
            ),
        )
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (
                t_base + 60,
                "READY",
                json.dumps([{"pci": 101, "earfcn": 1950, "mib": {"dl_bw": "n100", "phich": "half"}}]),
            ),
        )
        # Watchdog CELL_RECONFIG event 30s later on the same frequency (within 180s window)
        conn.execute(
            "INSERT INTO events VALUES (?,?,?)",
            (
                t_base + 90,
                "CELL_RECONFIG",
                json.dumps({"dl_bw": "n100", "phich": "half", "part_earfcn": "1", "pci": 101, "earfcn": 1950}),
            ),
        )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        reconfigs = [e for e in bundle["evts"] if e["rule"] == "CELL_RECONFIG"]
        self.assertEqual(len(reconfigs), 1)
        self.assertAlmostEqual(reconfigs[0]["mhz"], 2110.0, places=1)
        self.assertEqual(reconfigs[0]["layer"], "lte")

    def test_field_bundle_normalizes_watch_keys_and_tags_event_layers(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            ("AA:BB:CC:DD:EE:11", "UpperAP", 6, 2437, -55, "WPA2", "Test", now - 3600, now),
        )
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 300, "READY", json.dumps([{"pci": 101, "earfcn": 5180}])),
        )
        base_t = now - 3000
        conn.execute("INSERT INTO events VALUES (?,?,?)", (base_t, "NEW_BSSID", "AA:BB:CC:DD:EE:11"))
        conn.execute("INSERT INTO events VALUES (?,?,?)", (base_t + 300, "WATCHLIST_SEEN", "w:AA:BB:CC:DD:EE:11"))
        conn.execute("INSERT INTO events VALUES (?,?,?)", (base_t + 600, "NEW_CELL", "L:202:1950"))
        conn.execute("INSERT INTO events VALUES (?,?,?)", (base_t + 900, "WATCHLIST_SEEN", "L:101:5180"))
        # Legacy uppercase, padded, and lowercase Wi-Fi watch keys + case-sensitive LTE keys
        conn.execute("INSERT INTO watch VALUES (?)", ("w:AA:BB:CC:DD:EE:11",))
        conn.execute("INSERT INTO watch VALUES (?)", (" w: aa:bb:cc:dd:ee:11 ",))
        conn.execute("INSERT INTO watch VALUES (?)", ("L:202:1950",))
        conn.execute("INSERT INTO watch VALUES (?)", ("c:101",))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        self.assertEqual(
            bundle["watch"],
            ["w:aa:bb:cc:dd:ee:11", "c:202", "c:101"],
        )
        self.assertEqual(
            [(e["rule"], e["layer"]) for e in bundle["evts"]],
            [
                ("NEW_BSSID", "wifi"),
                ("WATCHLIST_SEEN", "wifi"),
                ("NEW_CELL", "lte"),
                ("WATCHLIST_SEEN", "lte"),
            ],
        )

    def test_do_action_normalizes_watch_add_and_deletes_mixed_case_watch_del(self):
        from unittest import mock

        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL)")
        # Seed legacy uppercase Wi-Fi row and LTE rows
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("w:AA:BB:CC:DD:EE:FF", 100.0))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("L:202:1950", 100.0))
        conn.execute("INSERT INTO watch VALUES (?, ?)", ("c:101", 100.0))
        conn.commit()
        conn.close()

        with mock.patch.object(deck_server, "verify_auth_token", return_value=True), \
             mock.patch.object(deck_server, "evt"):
            # watch_add normalizes uppercase w: key and canonicalizes L:<pci>:<earfcn> to c:<pci>
            self.assertEqual(
                deck_server.do_action({"action": "watch_add", "key": " w:11:22:33:AA:BB:CC "}),
                {"ok": True},
            )
            self.assertEqual(
                deck_server.do_action({"action": "watch_add", "key": "L:303:66786"}),
                {"ok": True},
            )
            with sqlite3.connect(self.db_path) as check:
                keys = [r[0] for r in check.execute("SELECT key FROM watch ORDER BY key")]
            self.assertIn("w:11:22:33:aa:bb:cc", keys)
            self.assertNotIn(" w:11:22:33:AA:BB:CC ", keys)
            self.assertIn("c:303", keys)
            self.assertNotIn("L:303:66786", keys)

            # watch_del with lowercase w: key removes legacy uppercase row
            self.assertEqual(
                deck_server.do_action({"action": "watch_del", "key": "w:aa:bb:cc:dd:ee:ff"}),
                {"ok": True},
            )
            # watch_del with uppercase w: key removes normalized lowercase row
            self.assertEqual(
                deck_server.do_action({"action": "watch_del", "key": "w:11:22:33:AA:BB:CC"}),
                {"ok": True},
            )
            # watch_del with wrong-case LTE key must NOT delete case-sensitive L: row
            self.assertEqual(
                deck_server.do_action({"action": "watch_del", "key": "l:202:1950"}),
                {"ok": True},
            )
            with sqlite3.connect(self.db_path) as check:
                remaining = sorted(r[0] for r in check.execute("SELECT key FROM watch"))
            self.assertEqual(remaining, ["L:202:1950", "c:101", "c:303"])

    def test_field_bundle_projects_evil_twin_and_cipher_events_with_metadata(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        b_trans = "aa:bb:cc:dd:ee:99"
        b_steady = "aa:bb:cc:dd:ee:11"
        b_open = "aa:bb:cc:dd:ee:22"
        b_wpa = "aa:bb:cc:dd:ee:33"
        b_unk = "aa:bb:cc:dd:ee:44"
        conn.executemany(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (b_trans, "CorpWiFi", 6, 2437, -58, "WPA2", "RogueVendor", now - 600, now - 60),
                (b_steady, "CorpWiFi", 6, 2437, -52, "WPA2", "CorpVendor", now - 7200, now - 60),
                (b_open, "GuestOpen", 11, 2462, -64, "OPEN", "TestVendor", now - 3600, now - 60),
                (b_wpa, "LegacyWPA", 36, 5180, -68, "WPA-PSK", "TestVendor", now - 3600, now - 60),
                (b_unk, "MysteryAP", 149, 5745, -72, "?", "TestVendor", now - 3600, now - 60),
            ],
        )
        # Transient AP has only 2 RSSI samples (< 3 minimum) -> omitted from keys_out
        for step in range(2):
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                ("w:" + b_trans, now - (step + 1) * 120, -58),
            )
        # Steady AP has 4 RSSI samples -> included in keys_out
        for step in range(4):
            conn.execute(
                "INSERT INTO rssi_hist VALUES (?,?,?)",
                ("w:" + b_steady, now - (step + 1) * 120, -52),
            )
        # Single active LTE cell for legacy PCI resolution (no persistent contact key)
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 300, "READY", json.dumps([{"pci": 101, "earfcn": 5180}])),
        )
        base_t = now - 3000
        events_to_insert = [
            (base_t + 0, "EVIL_TWIN", f"CorpWiFi: {b_trans}@2437 vs {b_steady}@2437"),
            # Second MAC fallback when first MAC is not in wifi table
            (base_t + 300, "EVIL_TWIN", f"CorpWiFi: ff:ff:ff:ff:ff:01@2437 vs {b_steady}@2437"),
            (base_t + 600, "CIPHER_OPEN", f"GuestOpen {b_open}"),
            (base_t + 900, "CIPHER_WPA-PSK", f"LegacyWPA {b_wpa}"),
            (base_t + 1200, "CIPHER_?", f"MysteryAP {b_unk}"),
            # Unresolved EVIL_TWIN (neither MAC in wifi table) -> must be skipped
            (base_t + 1500, "EVIL_TWIN", "GhostSSID: de:ad:be:ef:00:01@2412 vs de:ad:be:ef:00:02@2412"),
            # Legacy LTE NEW_CELL -> resolves MHz without emitter key
            (base_t + 1800, "NEW_CELL", "101:4096"),
        ]
        conn.executemany("INSERT INTO events VALUES (?,?,?)", events_to_insert)
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        keys_set = {item["k"] for item in bundle["keys"]}
        self.assertIn("w:" + b_steady, keys_set)
        self.assertNotIn("w:" + b_trans, keys_set)

        evts = bundle["evts"]
        self.assertEqual(
            [(e["rule"], e["mhz"]) for e in evts],
            [
                ("EVIL_TWIN", 2437.0),
                ("EVIL_TWIN", 2437.0),
                ("CIPHER_OPEN", 2462.0),
                ("CIPHER_WPA-PSK", 5180.0),
                ("CIPHER_?", 5745.0),
                ("NEW_CELL", 746.0),
            ],
        )
        # Transient EVIL_TWIN carries resolved Wi-Fi key & concise detail
        self.assertEqual(evts[0]["k"], "w:" + b_trans)
        self.assertIn("CorpWiFi:", evts[0]["detail"])
        # Second-MAC fallback resolves to b_steady
        self.assertEqual(evts[1]["k"], "w:" + b_steady)
        # Cipher alerts carry Wi-Fi keys & details
        self.assertEqual(evts[2]["k"], "w:" + b_open)
        self.assertEqual(evts[2]["detail"], f"GuestOpen {b_open}")
        self.assertEqual(evts[3]["k"], "w:" + b_wpa)
        self.assertEqual(evts[4]["k"], "w:" + b_unk)
        # Single-cell legacy LTE event resolves unique L:<pci>:<earfcn> key while keeping detail
        self.assertEqual(evts[5]["k"], "L:101:5180")
        self.assertEqual(evts[5]["detail"], "101:4096")

    def test_field_bundle_truncates_event_detail_and_preserves_dedup_and_400_cap(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:77"
        conn.execute(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            (bssid, "LongDetailAP", 6, 2437, -55, "OPEN", "Test", now - 80000, now),
        )
        # Long detail payload -> truncated to <= _FIELD_EVENT_DETAIL_MAX
        long_payload = f"LongSSID_{'X' * 220} {bssid}"
        conn.execute("INSERT INTO events VALUES (?,?,?)", (now - 1000, "CIPHER_OPEN", long_payload))
        # Duplicate EVIL_TWIN within 180s on same frequency -> deduplicated to 1
        conn.execute("INSERT INTO events VALUES (?,?,?)", (now - 500, "EVIL_TWIN", f"S1: {bssid}@2437"))
        conn.execute("INSERT INTO events VALUES (?,?,?)", (now - 420, "EVIL_TWIN", f"S1: {bssid}@2437"))
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        cipher_evts = [e for e in bundle["evts"] if e["rule"] == "CIPHER_OPEN"]
        self.assertEqual(len(cipher_evts), 1)
        self.assertLessEqual(len(cipher_evts[0]["detail"]), deck_server._FIELD_EVENT_DETAIL_MAX)
        self.assertTrue(cipher_evts[0]["detail"].endswith("..."))
        evil_evts = [e for e in bundle["evts"] if e["rule"] == "EVIL_TWIN"]
        self.assertEqual(len(evil_evts), 1)

        # Verify 400-event cap is preserved
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM events")
        base_t = now - 85000
        # 420 events spaced 200s apart (> 180s dedup window) -> capped to latest 400
        for idx in range(420):
            conn.execute(
                "INSERT INTO events VALUES (?,?,?)",
                (base_t + idx * 200, "CIPHER_OPEN", f"AP{idx} {bssid}"),
            )
        conn.commit()
        conn.close()

        bundle_cap = deck_server.field_bundle()
        self.assertEqual(len(bundle_cap["evts"]), 400)
        self.assertEqual(bundle_cap["evts"][-1]["detail"], f"AP419 {bssid}")

    def test_field_bundle_key_aware_dedup_preserves_co_channel_emitters(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        bssid1 = "aa:bb:cc:dd:ee:01"
        bssid2 = "aa:bb:cc:dd:ee:02"
        conn.executemany(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (bssid1, "CorpWiFi", 6, 2437, -55, "WPA2", "VendorA", now - 3600, now),
                (bssid2, "CorpWiFi", 6, 2437, -58, "WPA2", "VendorB", now - 3600, now),
            ],
        )
        t_base = now - 600
        # Two distinct Wi-Fi BSSIDs emitting EVIL_TWIN on 2437 MHz within 60s
        conn.execute(
            "INSERT INTO events VALUES (?,?,?)",
            (t_base, "EVIL_TWIN", f"CorpWiFi: {bssid1}@2437 vs ff:ff:ff:ff:ff:01@2437"),
        )
        conn.execute(
            "INSERT INTO events VALUES (?,?,?)",
            (t_base + 60, "EVIL_TWIN", f"CorpWiFi: {bssid2}@2437 vs ff:ff:ff:ff:ff:02@2437"),
        )
        # Same BSSID emitting EVIL_TWIN again within 180s -> still deduplicated
        conn.execute(
            "INSERT INTO events VALUES (?,?,?)",
            (t_base + 120, "EVIL_TWIN", f"CorpWiFi: {bssid1}@2437 vs ff:ff:ff:ff:ff:03@2437"),
        )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        evil_evts = [e for e in bundle["evts"] if e["rule"] == "EVIL_TWIN"]
        self.assertEqual(len(evil_evts), 2)
        self.assertEqual([e["k"] for e in evil_evts], ["w:" + bssid1, "w:" + bssid2])
        self.assertEqual([e["mhz"] for e in evil_evts], [2437.0, 2437.0])

    def test_field_bundle_tiered_400_budget_protects_security_alerts_under_new_bssid_churn(self):
        conn = _create_field_db(self.db_path)
        now = time.time()
        # Seed 20 Wi-Fi channels and 1 LTE cell
        wifi_rows = []
        channels = [2412, 2417, 2422, 2427, 2432, 2437, 2442, 2447, 2452, 2457,
                    2462, 5180, 5200, 5220, 5240, 5745, 5765, 5785, 5805, 5825]
        for idx in range(410):
            bssid = f"02:00:00:00:{(idx // 256):02x}:{(idx % 256):02x}"
            mhz = channels[idx % len(channels)]
            wifi_rows.append((bssid, f"ChurnAP{idx}", 6, mhz, -70, "WPA2", "Test", now - 80000, now))
        b_evil = "aa:bb:cc:dd:ee:10"
        b_cipher = "aa:bb:cc:dd:ee:20"
        b_watch = "aa:bb:cc:dd:ee:30"
        wifi_rows.extend([
            (b_evil, "EvilAP", 6, 2437, -55, "WPA2", "Test", now - 80000, now),
            (b_cipher, "OpenAP", 11, 2462, -60, "OPEN", "Test", now - 80000, now),
            (b_watch, "WatchAP", 36, 5180, -62, "WPA2", "Test", now - 80000, now),
        ])
        conn.executemany("INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)", wifi_rows)
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 70000, "READY", json.dumps([{"pci": 42, "earfcn": 1300}])),
        )

        # Seed 4 security alerts earlier than 410 NEW_BSSID rows
        t_start = now - 75000
        alert_rows = [
            (t_start + 0, "EVIL_TWIN", f"EvilAP: {b_evil}@2437"),
            (t_start + 10, "CIPHER_OPEN", f"OpenAP {b_cipher}"),
            (t_start + 20, "WATCHLIST_SEEN", f"w:{b_watch}"),
            (t_start + 30, "CELL_RECONFIG", json.dumps({"pci": 42, "dl_bw": "n50"})),
        ]
        conn.executemany("INSERT INTO events VALUES (?,?,?)", alert_rows)
        churn_rows = [
            (t_start + 500 + idx * 10, "NEW_BSSID", f"02:00:00:00:{(idx // 256):02x}:{(idx % 256):02x}")
            for idx in range(410)
        ]
        conn.executemany("INSERT INTO events VALUES (?,?,?)", churn_rows)
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        evts = bundle["evts"]
        self.assertEqual(len(evts), 400)
        # Output must be sorted chronologically by timestamp
        timestamps = [e["t"] for e in evts]
        self.assertEqual(timestamps, sorted(timestamps))
        # All 4 earlier security alerts must survive at the start
        self.assertEqual(
            [e["rule"] for e in evts[:4]],
            ["EVIL_TWIN", "CIPHER_OPEN", "WATCHLIST_SEEN", "CELL_RECONFIG"],
        )
        # Remaining 396 slots are filled by the 396 newest NEW_BSSID rows (idx 14..409)
        nb_evts = [e for e in evts if e["rule"] == "NEW_BSSID"]
        self.assertEqual(len(nb_evts), 396)
        self.assertEqual(nb_evts[0]["k"], "w:02:00:00:00:00:0e")
        self.assertEqual(nb_evts[-1]["k"], f"w:02:00:00:00:{(409 // 256):02x}:{(409 % 256):02x}")

    def test_field_bundle_resolves_unique_lte_key_and_keeps_ambiguous_pci_none(self):
        # 1. Single L:42:1300 track resolves k="L:42:1300" across all legacy/PCI-only formats
        conn = _create_field_db(self.db_path)
        now = time.time()
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (now - 600, "READY", json.dumps([{"pci": 42, "earfcn": 1300}])),
        )
        t0 = now - 3000
        conn.executemany(
            "INSERT INTO events VALUES (?,?,?)",
            [
                (t0 + 0, "CELL_RECONFIG", json.dumps({"pci": 42, "dl_bw": "n50"})),
                (t0 + 300, "CELL_RECONFIG", json.dumps({"dl_bw": "n100", "phich": "half"})),
                (t0 + 600, "WATCHLIST_SEEN", "c:42"),
                (t0 + 900, "NEW_CELL", "42:1300"),
                (t0 + 1200, "NEW_CELL", "42:?"),
            ],
        )
        conn.commit()
        conn.close()

        bundle = deck_server.field_bundle()
        self.assertEqual(len(bundle["evts"]), 5)
        for ev in bundle["evts"]:
            self.assertEqual(ev.get("k"), "L:42:1300", f"Expected L:42:1300 for {ev}")
            self.assertAlmostEqual(ev["mhz"], 1815.0, places=1)
            self.assertEqual(ev["layer"], "lte")

        # 2. Two tracks sharing PCI 42 on same MHz (Band 4 EARFCN 1950 & Band 66 EARFCN 66436 -> 2110.0 MHz)
        #    resolve frequency unambiguously, but k must remain None.
        conn = sqlite3.connect(self.db_path)
        conn.execute("DELETE FROM cells")
        conn.execute("DELETE FROM events")
        conn.execute(
            "INSERT INTO cells VALUES (?,?,?)",
            (
                now - 600,
                "READY",
                json.dumps([
                    {"pci": 42, "earfcn": 1950},
                    {"pci": 42, "earfcn": 66436},
                ]),
            ),
        )
        conn.executemany(
            "INSERT INTO events VALUES (?,?,?)",
            [
                (t0 + 0, "CELL_RECONFIG", json.dumps({"pci": 42, "dl_bw": "n50"})),
                (t0 + 300, "CELL_RECONFIG", json.dumps({"dl_bw": "n100", "phich": "half"})),
                (t0 + 600, "WATCHLIST_SEEN", "c:42"),
                (t0 + 900, "NEW_CELL", "42:1300"),
                (t0 + 1200, "NEW_CELL", "42:?"),
            ],
        )
        conn.commit()
        conn.close()

        bundle_same_mhz = deck_server.field_bundle()
        self.assertEqual(len(bundle_same_mhz["evts"]), 5)
        for ev in bundle_same_mhz["evts"]:
            self.assertNotIn("k", ev, f"Expected k=None for ambiguous PCI 42: {ev}")
            self.assertAlmostEqual(ev["mhz"], 2110.0, places=1)

        # 3. Two tracks sharing PCI 42 on different MHz (EARFCN 1300 & 5180) -> _resolve_event_meta returns k=None
        mhz_map = {"L:42:1300": 1815.0, "L:42:5180": 746.0}
        pci_mhz = {"42": {1815.0, 746.0}}
        pci_keys = {"42": {"L:42:1300", "L:42:5180"}}
        all_lte_mhz = {1815.0, 746.0}
        all_lte_keys = {"L:42:1300", "L:42:5180"}
        for kind, payload in [
            ("CELL_RECONFIG", json.dumps({"pci": 42, "dl_bw": "n50"})),
            ("WATCHLIST_SEEN", "c:42"),
            ("NEW_CELL", "42:1300"),
            ("NEW_CELL", "42:?"),
        ]:
            mhz, key, layer = deck_server._resolve_event_meta(
                kind, payload, mhz_map, pci_mhz, all_lte_mhz, pci_keys, all_lte_keys
            )
            self.assertIsNone(key)
            self.assertIsNone(mhz)
            self.assertIsNone(layer)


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
        tm_live_end = cls.html.index('$("tmsl").oninput=', tm_end)
        cls.tm_live_js = cls.html[tm_end:tm_live_end]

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
            self.assertAlmostEqual(
                prev[3], cur[2], msg="FSEG x-fractions must be contiguous"
            )
            self.assertLess(cur[0], cur[1])
            self.assertLess(cur[2], cur[3])

        self.assertIn("i<FSEG.length", self.field_js)
        self.assertIn("m<FSEG[0][0]?0:FW", self.field_js)
        # Verify LTE ticks exist in FT below 2400 MHz.
        ft_match = re.search(r"var FT=\[([^\]]+)\];", self.field_js)
        self.assertIsNotNone(ft_match, "FT tick array not found")
        ticks = [int(tok.strip()) for tok in ft_match.group(1).split(",")]
        self.assertTrue(
            any(t < 1000 for t in ticks), "Expected low-band LTE ticks in FT"
        )
        self.assertTrue(
            any(1700 <= t < 2380 for t in ticks), "Expected mid-band LTE ticks in FT"
        )

    def test_evt_toggle_decoupled_from_build_field(self):
        self.assertRegex(
            self.field_js,
            r'if\(k==="wifi"\|\|k==="lte"\)buildField\(\);',
        )
        self.assertNotRegex(
            self.field_js,
            r'if\(k==="wifi"\|\|k==="lte"\|\|k==="evt"\)buildField\(\);',
        )
        self.assertIn("addEventListener(\"resize\",onFieldResize);", self.field_js)
        self.assertIn("putImageData(FIMG_DATA,0,0)", self.field_js)

    def test_tmset_calls_start_field_loop(self):
        self.assertIn("startFieldLoop()", self.tm_js)
        self.assertNotIn("fieldLoop()", self.tm_js)

    def test_field_loop_dedup_and_visibility_guards(self):
        self.assertIn(
            "function stopFieldLoop(){if(FRAF){cancelAnimationFrame(FRAF);FRAF=0;}if(FRETRY_T){clearTimeout(FRETRY_T);FRETRY_T=0;}F_DIRTY=true;F_LAST_TS=0;F_KB_TGT=null;F_HOVER_TGT=null;}",
            self.field_js,
        )
        self.assertIn(
            'function fieldLoop(ts){if(FRAF){cancelAnimationFrame(FRAF);FRAF=0;}if(VIEW!=="field"||!FIMG||document.hidden){stopFieldLoop();return;}',
            self.field_js,
        )
        self.assertIn(
            'function startFieldLoop(){F_DIRTY=true;F_LAST_TS=0;if(VIEW==="field"&&FIMG&&!document.hidden&&!FRAF)FRAF=requestAnimationFrame(fieldLoop);}',
            self.field_js,
        )
        fl_start = self.field_js.index("function fieldLoop(ts){")
        fl_end = self.field_js.index("function stopFieldLoop(){", fl_start)
        fl_body = self.field_js[fl_start:fl_end]
        self.assertNotIn("clearRect(", fl_body)
        self.assertNotIn("lastMi(", fl_body)
        self.assertNotIn("F.keys", fl_body)
        self.assertIn("drawImage(FIMG,0,0,FW,2,0,0,FW,2)", fl_body)
        self.assertIn("startFieldLoop()", self.tm_live_js)
        self.assertIn("F_DIRTY=true", self.tm_live_js)
        set_view_start = self.html.index("function setView(")
        set_view_end = self.html.index("function connect(", set_view_start)
        set_view_js = self.html[set_view_start:set_view_end]
        self.assertIn('v!=="field"', set_view_js)
        self.assertIn("stopFieldLoop()", set_view_js)

        vis_match = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);',
            self.html,
        )
        self.assertIsNotNone(vis_match, "visibilitychange listener not found")
        vis_js = vis_match.group(0)
        self.assertIn("document.hidden", vis_js)
        self.assertIn("stopFieldLoop()", vis_js)
        self.assertIn('VIEW==="field"', vis_js)
        self.assertIn("startFieldLoop()", vis_js)

    def test_chrome_56_strict_es5_and_css_avoids_gap(self):
        # Check #v-field CSS block has no CSS gap property
        m_css = re.search(
            r"/\* ==== SPECTRUM FIELD / PRESENCE / GRAPH ==== \*/(.*?)#presNow",
            self.html,
            re.DOTALL,
        )
        self.assertIsNotNone(m_css)
        css_block = m_css.group(1)
        self.assertNotRegex(css_block, r"(^|[;{\s])gap\s*:")
        self.assertIn(
            "#v-field.on{display:flex;flex-direction:column;overflow:hidden}", css_block
        )
        self.assertIn("#fieldWrap{flex:1 1 0;min-height:0;", css_block)

        prov_start = self.html.index("function _fpProvErr(")
        prov_end = self.html.index("var HUD_CONS=", prov_start)
        prov_js = self.html[prov_start:prov_end]
        refresh_start = self.html.index("function refreshStaleEndpoints(")
        refresh_end = self.html.index("function setView(", refresh_start)
        refresh_js = self.html[refresh_start:refresh_end]

        combined = self.tm_js + "\n" + self.tm_live_js + "\n" + self.field_js + "\n" + prov_js + "\n" + refresh_js
        # Disallow ES6+ constructs and ResizeObserver in edited blocks.
        es6_patterns = [
            (r"\blet\s+", "let declaration"),
            (r"\bconst\s+", "const declaration"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async keyword"),
            (r"\bawait\b", "await keyword"),
            (r"\bResizeObserver\b", "ResizeObserver"),
        ]
        for pattern, label in es6_patterns:
            self.assertIsNone(
                re.search(pattern, combined),
                f"Non-ES5 construct ({label}) found in Spectrum Field / tmSet JS",
            )

    def test_field_periodic_refresh_and_provenance_guards_static(self):
        self.assertIn("Array.isArray(d.keys)", self.field_js)
        self.assertIn("scheduleFieldRetry()", self.field_js)
        self.assertIn("FLOAD_INFLIGHT", self.field_js)
        self.assertIn(
            'setInterval(function(){if(!document.hidden&&VIEW==="field")loadField();},60000);',
            self.field_js,
        )
        refresh_start = self.html.index("function refreshStaleEndpoints(")
        refresh_end = self.html.index("function setView(", refresh_start)
        refresh_js = self.html[refresh_start:refresh_end]
        self.assertIn("loadField();", refresh_js)
        prov_start = self.html.index("function _fpProvErr(")
        prov_end = self.html.index("var HUD_CONS=", prov_start)
        prov_js = self.html[prov_start:prov_end]
        self.assertIn("!r.ok", prov_js)
        self.assertIn('typeof d.fix_n!=="number"', prov_js)
        self.assertIn("_LAST_FETCH.fpProv=0;", prov_js)

    def test_tm_freeze_and_future_marker_filter_static(self):
        self.assertIn("F_LAST_TM_PLAY=false", self.field_js)
        fl_start = self.field_js.index("function fieldLoop(ts){")
        fl_end = self.field_js.index("function stopFieldLoop(){", fl_start)
        fl_body = self.field_js[fl_start:fl_end]
        self.assertIn("TM.play!==F_LAST_TM_PLAY", fl_body)
        self.assertIn("F_LAST_TM_PLAY=TM.play", fl_body)
        self.assertIn("var shouldLoop=(!TM.on||(TM.play&&hasPulse));", fl_body)
        self.assertIn("if(shouldLoop)FRAF=requestAnimationFrame(fieldLoop);", fl_body)
        self.assertIn("var tmPaused=!!(TM.on&&!TM.play);", fl_body)
        self.assertIn("if(tmOn&&ep.t>TM.t)continue;", fl_body)

        sync_start = self.field_js.index("function syncFieldSize(){")
        sync_end = self.field_js.index("function onFieldResize(){", sync_start)
        sync_body = self.field_js[sync_start:sync_end]
        self.assertIn("startFieldLoop();", sync_body)

        tmpb_start = self.html.index('$("tmpb").onclick=function(){')
        tmpb_end = self.html.index("function tmOpen(){", tmpb_start)
        tmpb_js = self.html[tmpb_start:tmpb_end]
        self.assertEqual(tmpb_js.count("startFieldLoop()"), 2)

        # Chrome 56 ES5 compliance on all touched blocks
        for pattern, label in [
            (r"\blet\s+", "let"),
            (r"\bconst\s+", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, tmpb_js + "\n" + sync_body + "\n" + fl_body),
                f"Found non-ES5 construct ({label}) in edited Spectrum Field / tmpb blocks",
            )

    def test_load_field_etag_and_304_caching_static_and_es5(self):
        import subprocess

        self.assertIn("var F=null,FETAG=null,", self.field_js)
        lf_start = self.field_js.index("function loadField(){")
        lf_end = self.field_js.index('setInterval(function(){if(!document.hidden&&VIEW==="field")loadField();},60000);', lf_start)
        lf_body = self.field_js[lf_start:lf_end]

        self.assertIn('var opts=(FETAG&&F)?{headers:{"If-None-Match":FETAG}}:undefined;', lf_body)
        self.assertIn('fetch("/api/field",opts)', lf_body)
        self.assertIn('r.headers&&typeof r.headers.get==="function"', lf_body)
        self.assertIn("r.status===304", lf_body)
        self.assertLess(
            lf_body.index("r.status===304"),
            lf_body.index("r.json()"),
            "HTTP 304 must short-circuit before r.json()",
        )
        self.assertIn("FETAG=res.etag||null;", lf_body)
        self.assertLess(
            lf_body.index("FETAG=res.etag||null;"),
            lf_body.index("if(!syncFieldSize())buildField();"),
            "FETAG must be updated before running syncFieldSize()/buildField()",
        )

        # Chrome 56 strict ES5 check (regex + acorn --ecma5 when installed)
        for pattern, label in [
            (r"\blet\s+", "let"),
            (r"\bconst\s+", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
        ]:
            self.assertIsNone(
                re.search(pattern, lf_body),
                f"Found non-ES5 construct ({label}) in loadField()",
            )
        acorn_bin = shutil.which("acorn")
        if acorn_bin:
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=lf_body,
                text=True,
                capture_output=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on loadField(): {proc.stderr}",
            )

    def test_field_watch_unification_and_es5_syntax(self):
        self.assertIn("var WATCH={},WATCH_SYNCED=false", self.html)
        self.assertIn("function fieldWatchSet(){", self.field_js)
        self.assertIn("function fieldWatchSig(){", self.field_js)
        self.assertIn("F_LAST_WATCH_SIG=\"\"", self.field_js)
        self.assertIn("watchSig!==F_LAST_WATCH_SIG", self.field_js)
        self.assertIn("F_LAST_WATCH_SIG=watchSig;", self.field_js)
        self.assertIn("var watchSet=fieldWatchSet();", self.field_js)

        fiw_start = self.field_js.index("function fieldIsWatched(ke){")
        fiw_end = self.field_js.index("function fieldVisibleEmitters(){", fiw_start)
        fiw_body = self.field_js[fiw_start:fiw_end]
        self.assertIn("fieldWatchSet()", fiw_body)
        self.assertNotIn("F.watch", fiw_body)

        ws_start = self.field_js.index("function fieldWatchSet(){")
        ws_end = self.field_js.index("function buildField(){", ws_start)
        ws_body = self.field_js[ws_start:ws_end]

        fm_start = self.html.index("function fm(){")
        fm_end = self.html.index("function fetchEST(){", fm_start)
        fm_body = self.html[fm_start:fm_end]
        self.assertIn("WATCH_SYNCED=true;", fm_body)
        self.assertIn("nextWatchSig!==prevWatchSig", fm_body)

        check_blocks = [
            ("fieldWatchSet/Sig", ws_body),
            ("fieldIsWatched", fiw_body),
            ("fm", fm_body),
        ]
        import shutil
        import subprocess
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        for name, code in check_blocks:
            for pattern, label in [
                (r"\blet\s+", "let"),
                (r"\bconst\s+", "const"),
                (r"=>", "arrow function"),
                (r"`", "template literal"),
                (r"\?\.", "optional chaining"),
                (r"\?\?", "nullish coalescing"),
                (r"\basync\b", "async"),
                (r"\bawait\b", "await"),
            ]:
                self.assertIsNone(
                    re.search(pattern, code),
                    f"Found non-ES5 construct ({label}) in {name}",
                )
            if acorn_bin and os.path.exists(acorn_bin):
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=code,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"acorn --ecma5 failed on {name}: {proc.stderr}",
                )


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright is not installed")
class TestSpectrumFieldBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.server_thread = threading.Thread(
            target=cls.httpd.serve_forever, daemon=True
        )
        cls.server_thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_field_page(self, field_data=None, viewport=None):
        field_payload = field_data or _make_mock_field()
        prov_payload = _make_mock_field_prov()
        vp = viewport or {"width": 1920, "height": 1200}
        page = self.browser.new_page(viewport=vp)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        page.goto(
            f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
        )
        # Dismiss cold-boot splash overlay
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        # Switch to Spectrum Field view
        page.evaluate("setView('field');")
        page.wait_for_function(
            "typeof F !== 'undefined' && F !== null && FIMG !== null"
        )
        page.wait_for_timeout(150)
        return page, errors

    def test_y_axis_labels_lte_hit_testing_events_toggle_and_1to1_sizing(self):
        field_data = _make_mock_field()
        page, errors = self._open_field_page(field_data)
        try:
            # 1. Verify Y-axis time labels & sub-2.4 GHz tick labels drawn by buildField()
            drawn_labels = page.evaluate(
                """() => {
                    var calls = [];
                    var orig = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                        calls.push({text: String(text), x: x, y: y});
                        return orig.apply(this, arguments);
                    };
                    try {
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillText = orig;
                    }
                    return {calls: calls, FW: FW, FH: FH};
                }"""
            )
            fh = drawn_labels["FH"]
            calls = drawn_labels["calls"]
            by_text = {c["text"]: c for c in calls}

            self.assertIn("NOW", by_text)
            self.assertIn("-24H", by_text)
            self.assertEqual(by_text["NOW"]["y"], 30)
            self.assertEqual(by_text["-24H"]["y"], fh - 6)

            time_labels = ["NOW"] + [f"-{h}H" for h in range(2, 26, 2)]
            ys = [by_text[lbl]["y"] for lbl in time_labels]
            for y in ys:
                self.assertGreaterEqual(y, 30)
                self.assertLessEqual(y, fh - 6)
            self.assertEqual(ys, sorted(ys))
            self.assertLess(ys[0], ys[-1])

            # Sub-2.4 GHz frequency ticks
            for tick in ("700", "880", "1900", "2150"):
                self.assertIn(tick, by_text)
                self.assertEqual(by_text[tick]["y"], 15)
            self.assertLess(by_text["700"]["x"], by_text["880"]["x"])
            self.assertLess(by_text["880"]["x"], by_text["1900"]["x"])
            self.assertLess(by_text["1900"]["x"], by_text["2150"]["x"])

            # 2. Verify sub-2.4 GHz fX/fInv mapping, clamping, and click hit-testing
            mapping = page.evaluate(
                """() => ({
                    fx500: fX(500),
                    fx622: fX(622),
                    fx746: fX(746),
                    fx1805: fX(1805),
                    fx2400: fX(2400),
                    fx6500: fX(6500),
                    inv746: fInv(fX(746)),
                    inv1805: fInv(fX(1805)),
                    invNeg: fInv(-50),
                    invOver: fInv(FW + 50),
                    FW: FW
                })"""
            )
            self.assertEqual(mapping["fx500"], 0)
            self.assertGreater(mapping["fx622"], 0)
            self.assertGreater(mapping["fx746"], mapping["fx622"])
            self.assertGreater(mapping["fx1805"], mapping["fx746"])
            self.assertGreater(mapping["fx2400"], mapping["fx1805"])
            self.assertEqual(mapping["fx6500"], mapping["FW"])
            self.assertAlmostEqual(mapping["inv746"], 746.0, places=3)
            self.assertAlmostEqual(mapping["inv1805"], 1805.0, places=3)
            self.assertEqual(mapping["invNeg"], 600)
            self.assertEqual(mapping["invOver"], 5900)

            # Intercept openDrawer to verify click hit-testing on LTE and -94 dBm Wi-Fi streaks
            page.evaluate(
                "window._opened = []; window.openDrawer = function(k) { window._opened.push(k); };"
            )
            for target_mhz, expected_key, dx_offset in [
                (746.0, "c:101", 0),
                (746.0, "c:101", 4),  # pixel-distance fallback <= 8px
                (1805.0, "c:202", 0),
                (2437.0, "w:aa:bb:cc:dd:ee:01", 0),  # -94 dBm Wi-Fi streak
            ]:
                pt = page.evaluate(
                    """(args) => {
                        var r = document.getElementById('field').getBoundingClientRect();
                        var cx = r.left + (fX(args.mhz) + args.dx) * (r.width / FW);
                        var cy = r.top + fY(1300) * (r.height / FH);
                        return {x: cx, y: cy};
                    }""",
                    {"mhz": target_mhz, "dx": dx_offset},
                )
                page.mouse.click(pt["x"], pt["y"])
                opened = page.evaluate("window._opened[window._opened.length - 1]")
                self.assertEqual(opened, expected_key)

            # 3. Verify EVENTS toggle removes static magenta markers from FIMG and canvas
            evt_pt = page.evaluate(
                """() => {
                    var e = F.evts[0];
                    var ami = (F.t1 - e.t) / 60;
                    return {x: Math.round(fX(e.mhz)), y: Math.round(fY(F.mins - 1 - ami))};
                }"""
            )
            px_on = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('field').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            # Magenta marker expected: high R, low G, high B
            self.assertGreater(
                px_on[0], 180, f"Expected magenta event pixel ON, got {px_on}"
            )
            self.assertLess(
                px_on[1], 60, f"Expected magenta event pixel ON, got {px_on}"
            )
            self.assertGreater(
                px_on[2], 90, f"Expected magenta event pixel ON, got {px_on}"
            )

            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(120)
            px_off = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('field').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            # Background #05070f = [5, 7, 15, 255]
            self.assertLess(
                px_off[0], 25, f"Expected event pixel removed when OFF, got {px_off}"
            )
            self.assertLess(
                px_off[1], 25, f"Expected event pixel removed when OFF, got {px_off}"
            )
            self.assertLess(
                px_off[2], 35, f"Expected event pixel removed when OFF, got {px_off}"
            )

            # Toggle EVENTS back on and verify restoration
            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(120)
            px_restored = page.evaluate(
                """(pt) => {
                    var ctx = document.getElementById('field').getContext('2d');
                    return Array.from(ctx.getImageData(pt.x, pt.y, 1, 1).data);
                }""",
                evt_pt,
            )
            self.assertGreater(
                px_restored[0],
                180,
                f"Expected magenta event pixel restored, got {px_restored}",
            )

            # 4. Verify 1:1 #field sizing and zero bottom clipping with #tmrail hidden and visible
            def _measure():
                return page.evaluate(
                    """() => {
                        var c = document.getElementById('field');
                        var vf = document.getElementById('v-field');
                        var cr = c.getBoundingClientRect();
                        var vr = vf.getBoundingClientRect();
                        return {
                            cw: c.width, ch: c.height,
                            FW: FW, FH: FH,
                            rw: cr.width, rh: cr.height,
                            cBottom: cr.bottom, vBottom: vr.bottom,
                            tmDisp: getComputedStyle(document.getElementById('tmrail')).display
                        };
                    }"""
                )

            m_hidden = _measure()
            self.assertEqual(m_hidden["tmDisp"], "none")
            self.assertEqual(m_hidden["cw"], m_hidden["FW"])
            self.assertEqual(m_hidden["ch"], m_hidden["FH"])
            self.assertAlmostEqual(m_hidden["rw"], m_hidden["cw"], delta=0.5)
            self.assertAlmostEqual(m_hidden["rh"], m_hidden["ch"], delta=0.5)
            self.assertLessEqual(m_hidden["cBottom"], m_hidden["vBottom"] + 0.5)

            # Open #tmrail via tmSet(60) and verify rAF guard across repeated tmSet() calls
            raf_max = page.evaluate(
                """() => {
                    var orig = window.requestAnimationFrame;
                    var pending = 0, maxPending = 0;
                    window.requestAnimationFrame = function(cb) {
                        if (cb === fieldLoop) {
                            pending++;
                            if (pending > maxPending) maxPending = pending;
                        }
                        return orig(function(ts) {
                            if (cb === fieldLoop) pending--;
                            cb(ts);
                        });
                    };
                    try {
                        for (var i = 1; i <= 10; i++) tmSet(i * 6);
                    } finally {
                        window.requestAnimationFrame = orig;
                    }
                    return maxPending;
                }"""
            )
            self.assertLessEqual(raf_max, 1, f"Expected <=1 active fieldLoop rAF, got {raf_max}")
            page.wait_for_timeout(100)
            m_tm = _measure()
            self.assertEqual(m_tm["tmDisp"], "flex")
            self.assertLess(m_tm["ch"], m_hidden["ch"])
            self.assertEqual(m_tm["cw"], m_tm["FW"])
            self.assertEqual(m_tm["ch"], m_tm["FH"])
            self.assertAlmostEqual(m_tm["rw"], m_tm["cw"], delta=0.5)
            self.assertAlmostEqual(m_tm["rh"], m_tm["ch"], delta=0.5)
            self.assertLessEqual(m_tm["cBottom"], m_tm["vBottom"] + 0.5)

            # tmLive keeps 1:1 sizing and zero clipping
            page.evaluate("tmLive();")
            page.wait_for_timeout(80)
            m_live = _measure()
            self.assertAlmostEqual(m_live["rw"], m_live["cw"], delta=0.5)
            self.assertAlmostEqual(m_live["rh"], m_live["ch"], delta=0.5)
            self.assertLessEqual(m_live["cBottom"], m_live["vBottom"] + 0.5)

            # Guard syncFieldSize() against zero dimensions when #v-field is hidden
            guard = page.evaluate(
                """() => {
                    var prevW = FW, prevH = FH;
                    setView('hud');
                    var res = syncFieldSize();
                    return {res: res, FW: FW, FH: FH, prevW: prevW, prevH: prevH};
                }"""
            )
            self.assertFalse(guard["res"])
            self.assertEqual(guard["FW"], guard["prevW"])
            self.assertEqual(guard["FH"], guard["prevH"])

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_y_axis_time_label_adaptive_stride_and_collision_guard_across_viewports(self):
        field_data = _make_mock_field()
        viewports = [
            (
                {"width": 1280, "height": 800},
                ["NOW"] + [f"-{h}H" for h in range(2, 26, 2)],
            ),
            (
                {"width": 800, "height": 1280},
                ["NOW", "-4H", "-8H", "-12H", "-16H", "-20H", "-24H"],
            ),
            (
                {"width": 360, "height": 800},
                ["NOW", "-6H", "-12H", "-18H", "-24H"],
            ),
        ]
        for vp, expected_labels in viewports:
            page, errors = self._open_field_page(field_data, viewport=vp)
            try:
                res = page.evaluate(
                    """() => {
                        var calls = [];
                        var orig = CanvasRenderingContext2D.prototype.fillText;
                        CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                            calls.push({text: String(text), x: x, y: y});
                            return orig.apply(this, arguments);
                        };
                        try {
                            buildField();
                        } finally {
                            CanvasRenderingContext2D.prototype.fillText = orig;
                        }
                        var gridRows = [];
                        for (var r = 0; r < FH; r++) {
                            if (FH_GRID[r]) gridRows.push(r);
                        }
                        return {calls: calls, FW: FW, FH: FH, gridRows: gridRows};
                    }"""
                )
                fw = res["FW"]
                fh = res["FH"]
                time_calls = [
                    c for c in res["calls"] if c["x"] == fw - 58
                ]
                texts = [c["text"] for c in time_calls]
                ys = [c["y"] for c in time_calls]

                self.assertEqual(
                    texts,
                    expected_labels,
                    f"Viewport {vp} (FH={fh}): unexpected time labels {texts}",
                )
                self.assertEqual(ys[0], 30, f"Viewport {vp}: NOW must anchor at y=30")
                self.assertEqual(
                    ys[-1], fh - 6, f"Viewport {vp}: -24H must anchor at y=FH-6"
                )
                self.assertEqual(
                    len(res["gridRows"]),
                    len(expected_labels) - 2,
                    f"Viewport {vp}: horizontal gridlines should match intermediate labels",
                )
                for idx in range(1, len(ys)):
                    dy = ys[idx] - ys[idx - 1]
                    self.assertGreater(
                        dy,
                        13.0,
                        f"Viewport {vp}: overlap between {texts[idx - 1]} ({ys[idx - 1]}) and {texts[idx]} ({ys[idx]})",
                    )
                    self.assertGreaterEqual(
                        dy,
                        18.0,
                        f"Viewport {vp}: spacing below 18px between {texts[idx - 1]} and {texts[idx]} (dy={dy})",
                    )
                self.assertEqual(errors, [], f"Viewport {vp} page errors: {errors}")
            finally:
                page.close()

        # Verify short canvas heights and non-standard F.mins windows
        page, errors = self._open_field_page(
            field_data, viewport={"width": 1280, "height": 800}
        )
        try:
            edge = page.evaluate(
                """() => {
                    function probe(fhVal, minsVal) {
                        var calls = [];
                        var orig = CanvasRenderingContext2D.prototype.fillText;
                        CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                            calls.push({text: String(text), x: x, y: y});
                            return orig.apply(this, arguments);
                        };
                        var oldH = FH, oldMins = F.mins;
                        try {
                            FH = fhVal;
                            F.mins = minsVal;
                            buildField();
                        } finally {
                            F.mins = oldMins;
                            FH = oldH;
                            CanvasRenderingContext2D.prototype.fillText = orig;
                        }
                        return calls.filter(function(c) { return c.x === FW - 58; });
                    }
                    return {
                        short50: probe(50, 1440),
                        tiny24: probe(24, 1440),
                        mins300: probe(300, 300),
                        mins90: probe(300, 90),
                        mins0: probe(300, 0)
                    };
                }"""
            )
            self.assertEqual(
                [c["text"] for c in edge["short50"]],
                ["NOW"],
                f"Expected only NOW for hF=50, got {edge['short50']}",
            )
            self.assertEqual(edge["short50"][0]["y"], 30)
            self.assertEqual(
                edge["tiny24"],
                [],
                f"Expected no time labels for hF=24, got {edge['tiny24']}",
            )
            self.assertEqual(
                [c["text"] for c in edge["mins300"]],
                ["NOW", "-2H", "-4H", "-5H"],
            )
            self.assertEqual(edge["mins300"][0]["y"], 30)
            self.assertEqual(edge["mins300"][-1]["y"], 294)
            self.assertEqual(
                [c["text"] for c in edge["mins90"]],
                ["NOW", "-1.5H"],
            )
            self.assertEqual(edge["mins0"], [])
            self.assertEqual(errors, [], f"Edge-case page errors: {errors}")
        finally:
            page.close()

    def test_field_loop_single_raf_across_40_tmset_hidden_and_view_switch(self):
        page, errors = self._open_field_page()
        try:
            # Instrument requestAnimationFrame/cancelAnimationFrame to track queued fieldLoop callbacks
            page.evaluate(
                """() => {
                    var origRaf = window.requestAnimationFrame.bind(window);
                    var origCaf = window.cancelAnimationFrame.bind(window);
                    window._rafState = {
                        queued: {},
                        maxQueued: 0,
                        fieldRuns: 0,
                        hidden: false
                    };
                    Object.defineProperty(document, 'hidden', {
                        configurable: true,
                        get: function() { return window._rafState.hidden; }
                    });
                    // Cancel any pre-existing FRAF from initial load and restart under instrumentation
                    stopFieldLoop();
                    window.requestAnimationFrame = function(cb) {
                        var id = origRaf(function(ts) {
                            if (window._rafState.queued[id]) {
                                delete window._rafState.queued[id];
                            }
                            if (cb === fieldLoop) {
                                window._rafState.fieldRuns++;
                            }
                            cb(ts);
                        });
                        if (cb === fieldLoop) {
                            window._rafState.queued[id] = true;
                            var cnt = Object.keys(window._rafState.queued).length;
                            if (cnt > window._rafState.maxQueued) {
                                window._rafState.maxQueued = cnt;
                            }
                        }
                        return id;
                    };
                    window.cancelAnimationFrame = function(id) {
                        if (window._rafState.queued[id]) {
                            delete window._rafState.queued[id];
                        }
                        return origCaf(id);
                    };
                    startFieldLoop();
                }"""
            )

            # 1. Run 40 tmSet calls and verify at most 1 queued fieldLoop callback remains
            after_tmset = page.evaluate(
                """() => {
                    for (var i = 1; i <= 40; i++) {
                        tmSet(i * 6);
                    }
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        maxQueued: window._rafState.maxQueued,
                        fraf: FRAF
                    };
                }"""
            )
            self.assertEqual(after_tmset["queued"], 1)
            self.assertLessEqual(after_tmset["maxQueued"], 1)
            self.assertNotEqual(after_tmset["fraf"], 0)

            # 2. Return to live mode and verify direct fieldLoop() calls cancel previous FRAF and never multiply chains
            after_direct = page.evaluate(
                """() => {
                    tmLive();
                    for (var i = 0; i < 5; i++) {
                        fieldLoop();
                    }
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        maxQueued: window._rafState.maxQueued,
                        fraf: FRAF
                    };
                }"""
            )
            self.assertEqual(after_direct["queued"], 1)
            self.assertLessEqual(after_direct["maxQueued"], 1)
            self.assertNotEqual(after_direct["fraf"], 0)

            # 3. Toggle document.hidden -> true and verify loop stops and stays stopped
            hidden_state = page.evaluate(
                """() => {
                    window._rafState.hidden = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    window._rafState.fieldRuns = 0;
                    tmSet(30);
                    startFieldLoop();
                    fieldLoop();
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        fraf: FRAF,
                        runs: window._rafState.fieldRuns
                    };
                }"""
            )
            self.assertEqual(hidden_state["queued"], 0)
            self.assertEqual(hidden_state["fraf"], 0)
            self.assertEqual(hidden_state["runs"], 0)
            page.wait_for_timeout(120)
            hidden_after_wait = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(hidden_after_wait["queued"], 0)
            self.assertEqual(hidden_after_wait["fraf"], 0)
            self.assertEqual(hidden_after_wait["runs"], 0)

            # 4. Toggle document.hidden -> false: paused TM repaints once and stops; live mode resumes continuous chain
            page.evaluate(
                """() => {
                    window._rafState.hidden = false;
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(120)
            resumed_paused = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    maxQueued: window._rafState.maxQueued,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(resumed_paused["queued"], 0)
            self.assertEqual(resumed_paused["fraf"], 0)
            self.assertEqual(resumed_paused["runs"], 1)

            page.evaluate("tmLive();")
            page.wait_for_timeout(120)
            resumed = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    maxQueued: window._rafState.maxQueued,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(resumed["queued"], 1)
            self.assertLessEqual(resumed["maxQueued"], 1)
            self.assertNotEqual(resumed["fraf"], 0)
            self.assertGreaterEqual(resumed["runs"], 2)

            # 5. Switch away via setView('hud') and verify loop cancels immediately
            after_leave = page.evaluate(
                """() => {
                    setView('hud');
                    window._rafState.fieldRuns = 0;
                    return {
                        queued: Object.keys(window._rafState.queued).length,
                        fraf: FRAF
                    };
                }"""
            )
            self.assertEqual(after_leave["queued"], 0)
            self.assertEqual(after_leave["fraf"], 0)
            page.wait_for_timeout(100)
            self.assertEqual(page.evaluate("window._rafState.fieldRuns"), 0)

            # 6. Switch back via setView('field') and verify single chain resumes
            page.evaluate("setView('field');")
            page.wait_for_timeout(120)
            after_return = page.evaluate(
                """() => ({
                    queued: Object.keys(window._rafState.queued).length,
                    maxQueued: window._rafState.maxQueued,
                    fraf: FRAF,
                    runs: window._rafState.fieldRuns
                })"""
            )
            self.assertEqual(after_return["queued"], 1)
            self.assertLessEqual(after_return["maxQueued"], 1)
            self.assertNotEqual(after_return["fraf"], 0)
            self.assertGreaterEqual(after_return["runs"], 1)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_imagedata_reuse_zero_fillrect_evt_decouple_and_debounced_resize(self):
        field_data = _make_mock_field()
        page, errors = self._open_field_page(field_data)
        try:
            # 1. Zero fillRect() calls, zero fColor() calls, and zero canvas/ImageData
            #    reallocations when rebuilding with unchanged FW and FH.
            rebuild_audit = page.evaluate(
                """() => {
                    var fillRectCalls = 0;
                    var fColorCalls = 0;
                    var createCanvasCalls = 0;
                    var createImageDataCalls = 0;
                    var putImageDataCalls = 0;
                    var prevCanvas = FIMG;
                    var prevData = FIMG_DATA;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origCreateImageData = CanvasRenderingContext2D.prototype.createImageData;
                    var origPutImageData = CanvasRenderingContext2D.prototype.putImageData;
                    var origCreateEl = document.createElement;
                    var origFColor = window.fColor;
                    CanvasRenderingContext2D.prototype.fillRect = function() {
                        fillRectCalls++;
                        return origFillRect.apply(this, arguments);
                    };
                    CanvasRenderingContext2D.prototype.createImageData = function() {
                        createImageDataCalls++;
                        return origCreateImageData.apply(this, arguments);
                    };
                    CanvasRenderingContext2D.prototype.putImageData = function() {
                        putImageDataCalls++;
                        return origPutImageData.apply(this, arguments);
                    };
                    document.createElement = function(tag) {
                        if (String(tag).toLowerCase() === 'canvas') createCanvasCalls++;
                        return origCreateEl.apply(this, arguments);
                    };
                    window.fColor = function() {
                        fColorCalls++;
                        return origFColor.apply(this, arguments);
                    };
                    try {
                        buildField();
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        CanvasRenderingContext2D.prototype.createImageData = origCreateImageData;
                        CanvasRenderingContext2D.prototype.putImageData = origPutImageData;
                        document.createElement = origCreateEl;
                        window.fColor = origFColor;
                    }
                    // Also verify fPack() matches Uint8ClampedArray RGBA bytes
                    var testBuf = new ArrayBuffer(4);
                    new Uint32Array(testBuf)[0] = fPack(12, 34, 56, 255);
                    var bytes = Array.from(new Uint8ClampedArray(testBuf));
                    return {
                        fillRectCalls: fillRectCalls,
                        fColorCalls: fColorCalls,
                        createCanvasCalls: createCanvasCalls,
                        createImageDataCalls: createImageDataCalls,
                        putImageDataCalls: putImageDataCalls,
                        sameCanvas: FIMG === prevCanvas,
                        sameData: FIMG_DATA === prevData,
                        packBytes: bytes
                    };
                }"""
            )
            self.assertEqual(rebuild_audit["fillRectCalls"], 0)
            self.assertEqual(rebuild_audit["fColorCalls"], 0)
            self.assertEqual(rebuild_audit["createCanvasCalls"], 0)
            self.assertEqual(rebuild_audit["createImageDataCalls"], 0)
            self.assertEqual(rebuild_audit["putImageDataCalls"], 2)
            self.assertTrue(rebuild_audit["sameCanvas"])
            self.assertTrue(rebuild_audit["sameData"])
            self.assertEqual(rebuild_audit["packBytes"], [12, 34, 56, 255])

            # 2. Clicking EVENTS toggles FL.evt and updates canvas without calling buildField(),
            #    while clicking WIFI still invokes buildField().
            page.evaluate(
                """() => {
                    window._bfCalls = 0;
                    var orig = window.buildField;
                    window.buildField = function() {
                        window._bfCalls++;
                        return orig.apply(this, arguments);
                    };
                }"""
            )
            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("window._bfCalls"), 0)
            self.assertEqual(page.evaluate("FL.evt"), 0)

            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(80)
            self.assertEqual(page.evaluate("window._bfCalls"), 0)
            self.assertEqual(page.evaluate("FL.evt"), 1)

            page.click('#fbar .tb[data-l="wifi"]')
            page.wait_for_timeout(50)
            self.assertEqual(page.evaluate("window._bfCalls"), 1)
            page.click('#fbar .tb[data-l="wifi"]')
            page.wait_for_timeout(50)
            self.assertEqual(page.evaluate("window._bfCalls"), 2)

            # 3. Firing 5 rapid viewport resizes invokes buildField() once after 150ms debounce.
            page.evaluate("window._bfCalls = 0;")
            for w, h in [(1800, 1100), (1700, 1050), (1600, 1000), (1500, 950), (1440, 900)]:
                page.set_viewport_size({"width": w, "height": h})
                page.wait_for_timeout(20)
            page.wait_for_timeout(300)
            self.assertEqual(page.evaluate("window._bfCalls"), 1)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_load_field_retry_recovery_without_lockout_and_clears_timer_on_leave(self):
        field_payload = _make_mock_field()
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        state = {"field_calls": 0, "fail_field": True}

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                state["field_calls"] += 1
                if state["fail_field"]:
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"error": "internal server error"}),
                    )
                else:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(field_payload),
                    )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "document.getElementById('fstat').textContent.indexOf('FIELD ERR:') === 0"
            )

            failed_state = page.evaluate(
                """() => ({
                    fnext: FNEXT,
                    fretry: FRETRY_T,
                    inflight: FLOAD_INFLIGHT,
                    fstat: document.getElementById('fstat').textContent
                })"""
            )
            self.assertEqual(failed_state["fnext"], 0)
            self.assertNotEqual(failed_state["fretry"], 0)
            self.assertFalse(failed_state["inflight"])
            self.assertIn("internal server error", failed_state["fstat"])
            self.assertEqual(state["field_calls"], 1)

            # Switching away from FIELD must clear the pending retry timer
            left_state = page.evaluate("setView('hud'); ({fretry: FRETRY_T})")
            self.assertEqual(left_state["fretry"], 0)

            # Switching back to FIELD is NOT locked out for 60s and retries immediately
            state["fail_field"] = False
            page.evaluate("setView('field');")
            page.wait_for_function(
                "typeof F !== 'undefined' && F !== null && FIMG !== null && FNEXT > 0"
            )
            recovered = page.evaluate(
                """() => ({
                    fnext: FNEXT,
                    fretry: FRETRY_T,
                    fretryN: FRETRY_N,
                    keysLen: F.keys.length,
                    fstat: document.getElementById('fstat').textContent
                })"""
            )
            self.assertGreater(recovered["fnext"], 0)
            self.assertEqual(recovered["fretry"], 0)
            self.assertEqual(recovered["fretryN"], 0)
            self.assertEqual(recovered["keysLen"], len(field_payload["keys"]))
            self.assertIn("EMITTERS", recovered["fstat"])
            self.assertGreaterEqual(state["field_calls"], 2)

            # Verify document.hidden clears a pending retry timer
            state["fail_field"] = True
            page.evaluate(
                """() => {
                    window._hiddenFlag = false;
                    Object.defineProperty(document, 'hidden', {
                        configurable: true,
                        get: function() { return window._hiddenFlag; }
                    });
                    FNEXT = 0;
                    loadField();
                }"""
            )
            page.wait_for_function("FRETRY_T !== 0")
            after_hide = page.evaluate(
                """() => {
                    window._hiddenFlag = true;
                    document.dispatchEvent(new Event('visibilitychange'));
                    return {fretry: FRETRY_T};
                }"""
            )
            self.assertEqual(after_hide["fretry"], 0)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_draw_fp_prov_http_401_and_500_guards(self):
        field_payload = _make_mock_field()
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        prov_mode = {"mode": "401"}

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                if prov_mode["mode"] == "401":
                    route.fulfill(
                        status=401,
                        content_type="application/json",
                        body=json.dumps({"error": "unauthorized"}),
                    )
                elif prov_mode["mode"] == "500":
                    route.fulfill(
                        status=500,
                        content_type="application/json",
                        body=json.dumps({"error": "internal server error"}),
                    )
                else:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(prov_payload),
                    )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "document.getElementById('fpProvMeta').textContent.indexOf('401') >= 0"
            )

            # 1. Initial HTTP 401: never renders literal 'undefined', resets _LAST_FETCH.fpProv
            s401 = page.evaluate(
                """() => ({
                    provText: document.getElementById('fpProv').textContent,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertNotIn("undefined", s401["provText"].lower())
            self.assertIn("UNAVAILABLE", s401["provText"])
            self.assertIn("401", s401["metaText"])
            self.assertNotIn("NO GPS FIX EVER", s401["metaText"])
            self.assertEqual(s401["lastFetch"], 0)

            # 2. Recovery on HTTP 200 renders real provenance counts
            prov_mode["mode"] = "200"
            page.evaluate("drawFPProv();")
            page.wait_for_function(
                "document.getElementById('fpProv').textContent.indexOf('NOFIX STREAK') >= 0"
            )
            s200 = page.evaluate(
                """() => ({
                    provHtml: document.getElementById('fpProv').innerHTML,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertIn("42", s200["provHtml"])
            self.assertIn("NO GPS FIX EVER", s200["metaText"])
            self.assertGreater(s200["lastFetch"], 0)

            # 3. Subsequent HTTP 500 preserves previous #fpProv content and never writes 'undefined'
            prov_mode["mode"] = "500"
            page.evaluate("drawFPProv();")
            page.wait_for_function(
                "document.getElementById('fpProvMeta').textContent.indexOf('500') >= 0"
            )
            s500 = page.evaluate(
                """() => ({
                    provHtml: document.getElementById('fpProv').innerHTML,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertEqual(s500["provHtml"], s200["provHtml"])
            self.assertNotIn("undefined", s500["provHtml"].lower())
            self.assertIn("500", s500["metaText"])
            self.assertNotIn("NO GPS FIX EVER", s500["metaText"])
            self.assertEqual(s500["lastFetch"], 0)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_field_prov_guards_unavailable_counts_and_invalid_last_fix_ts(self):
        field_payload = _make_mock_field()
        state = {
            "payload": {
                "fix_n": 0,
                "nofix_n": 3,
                "streak": 3,
                "last_fix_ts": None,
                "ring_n": -1,
                "talk_n": -1,
                "alerts_n": None,
            }
        }

        page = self.browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(state["payload"]),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "document.getElementById('fpProv').textContent.indexOf('RINGS UNAVAIL') >= 0"
            )

            # 1. Negative / null counts render UNAVAIL and null last_fix_ts renders NEVER
            s1 = page.evaluate(
                """() => ({
                    provText: document.getElementById('fpProv').textContent,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertIn("LAST FIX NEVER", s1["provText"])
            self.assertIn("RINGS UNAVAIL", s1["provText"])
            self.assertIn("TALKS UNAVAIL", s1["provText"])
            self.assertIn("ALERTS UNAVAIL", s1["provText"])
            self.assertNotIn("-1", s1["provText"])
            self.assertIn("NO GPS FIX EVER", s1["metaText"])
            self.assertGreater(s1["lastFetch"], 0)

            # 2. Out-of-range numeric last_fix_ts (1e20) must render UNAVAIL without RangeError or _fpProvErr(0)
            state["payload"] = {
                "fix_n": 2,
                "nofix_n": 1,
                "streak": 0,
                "last_fix_ts": 1e20,
                "ring_n": 0,
                "talk_n": -1,
                "alerts_n": 4,
            }
            page.evaluate("drawFPProv();")
            page.wait_for_function(
                "document.getElementById('fpProv').textContent.indexOf('LAST FIX UNAVAIL') >= 0"
            )
            s2 = page.evaluate(
                """() => ({
                    provText: document.getElementById('fpProv').textContent,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertIn("LAST FIX UNAVAIL", s2["provText"])
            self.assertIn("RINGS 0", s2["provText"])
            self.assertIn("TALKS UNAVAIL", s2["provText"])
            self.assertIn("ALERTS 4", s2["provText"])
            self.assertEqual(s2["metaText"], "GPS FIXES PROVEN")
            self.assertGreater(s2["lastFetch"], 0)

            # 3. Non-numeric string last_fix_ts must also render UNAVAIL without RangeError
            state["payload"] = {
                "fix_n": 2,
                "nofix_n": 1,
                "streak": 0,
                "last_fix_ts": "not-a-timestamp",
                "ring_n": 7,
                "talk_n": 2,
                "alerts_n": 0,
            }
            page.evaluate("drawFPProv();")
            page.wait_for_function(
                "document.getElementById('fpProv').textContent.indexOf('RINGS 7') >= 0"
            )
            s3 = page.evaluate(
                """() => ({
                    provText: document.getElementById('fpProv').textContent,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertIn("LAST FIX UNAVAIL", s3["provText"])
            self.assertIn("RINGS 7", s3["provText"])
            self.assertIn("TALKS 2", s3["provText"])
            self.assertIn("ALERTS 0", s3["provText"])
            self.assertEqual(s3["metaText"], "GPS FIXES PROVEN")
            self.assertGreater(s3["lastFetch"], 0)

            # 4. Valid finite last_fix_ts renders UTC timestamp
            state["payload"] = {
                "fix_n": 3,
                "nofix_n": 1,
                "streak": 0,
                "last_fix_ts": 1700000000,
                "ring_n": 5,
                "talk_n": 1,
                "alerts_n": 2,
            }
            page.evaluate("drawFPProv();")
            page.wait_for_function(
                "document.getElementById('fpProv').textContent.indexOf('2023-11-14 22:13:20Z') >= 0"
            )
            s4 = page.evaluate(
                """() => ({
                    provText: document.getElementById('fpProv').textContent,
                    metaText: document.getElementById('fpProvMeta').textContent,
                    lastFetch: _LAST_FETCH.fpProv
                })"""
            )
            self.assertIn("LAST FIX 2023-11-14 22:13:20Z", s4["provText"])
            self.assertEqual(s4["metaText"], "GPS FIXES PROVEN")
            self.assertGreater(s4["lastFetch"], 0)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_field_loop_throttled_active_and_idle_2px_scanline_blits_and_immediate_controls(self):
        field_data = _make_mock_field()
        page, errors = self._open_field_page(field_data)
        try:
            # 1. Active (~12fps, 83ms) pacing with pulsing overlays, zero clearRect, zero lastMi per frame
            active_res = page.evaluate(
                """() => {
                    stopFieldLoop();
                    var origRaf = window.requestAnimationFrame;
                    var origCaf = window.cancelAnimationFrame;
                    var origLastMi = window.lastMi;
                    var lastMiCalls = 0;
                    window.lastMi = function() {
                        lastMiCalls++;
                        return origLastMi.apply(this, arguments);
                    };
                    window.requestAnimationFrame = function() { return 1; };
                    window.cancelAnimationFrame = function() {};
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var origDraw = ctx.drawImage;
                    var origClear = ctx.clearRect;
                    var draws = [];
                    var clearCalls = 0;
                    ctx.drawImage = function() {
                        draws.push({argc: arguments.length, args: Array.prototype.slice.call(arguments, 1)});
                        return origDraw.apply(this, arguments);
                    };
                    ctx.clearRect = function() {
                        clearCalls++;
                        return origClear.apply(this, arguments);
                    };
                    try {
                        // Simulate 60fps timestamps over 500ms (30 frames at ~16.67ms each)
                        F_DIRTY = true;
                        F_LAST_TS = 0;
                        for (var f = 0; f < 30; f++) {
                            fieldLoop(1000 + f * (1000 / 60));
                        }
                    } finally {
                        ctx.drawImage = origDraw;
                        ctx.clearRect = origClear;
                        window.lastMi = origLastMi;
                        window.requestAnimationFrame = origRaf;
                        window.cancelAnimationFrame = origCaf;
                    }
                    return {
                        totalDraws: draws.length,
                        fullDraws: draws.filter(function(d) { return d.argc === 3; }).length,
                        stripDraws: draws.filter(function(d) { return d.argc === 9; }).length,
                        clearCalls: clearCalls,
                        lastMiCalls: lastMiCalls,
                        evtPts: F_EVT_PTS.length,
                        pulseEvts: F_PULSE_EVTS.length,
                        watchPts: F_WATCH_PTS.length
                    };
                }"""
            )
            # Over 500ms at 83ms pacing: t=1000 (initial) + 5 paced frames (~6 total, well below 30)
            self.assertGreaterEqual(active_res["totalDraws"], 5)
            self.assertLessEqual(active_res["totalDraws"], 8)
            self.assertEqual(active_res["fullDraws"], active_res["totalDraws"])
            self.assertEqual(active_res["stripDraws"], 0)
            self.assertEqual(active_res["clearCalls"], 0)
            self.assertEqual(active_res["lastMiCalls"], 0)
            self.assertEqual(active_res["evtPts"], 2)
            self.assertEqual(active_res["pulseEvts"], 1)
            self.assertEqual(active_res["watchPts"], 1)

            # 2. Idle (~8fps, 125ms) pacing with 2px scanline dirty-rect blits only,
            #    plus TM.on y=0..2 overlap preservation and immediate redraw on controls.
            idle_and_ctrl = page.evaluate(
                """() => {
                    stopFieldLoop();
                    var origRaf = window.requestAnimationFrame;
                    var origCaf = window.cancelAnimationFrame;
                    window.requestAnimationFrame = function() { return 1; };
                    window.cancelAnimationFrame = function() {};
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var origDraw = ctx.drawImage;
                    var origFill = ctx.fillRect;
                    var draws = [];
                    var fills = [];
                    ctx.drawImage = function() {
                        draws.push({argc: arguments.length, args: Array.prototype.slice.call(arguments, 1)});
                        return origDraw.apply(this, arguments);
                    };
                    ctx.fillRect = function(x, y, w, h) {
                        fills.push({style: this.fillStyle, x: x, y: y, w: w, h: h});
                        return origFill.apply(this, arguments);
                    };
                    var out = {};
                    try {
                        // Disable pulsing layers (evt=0, watch=0) -> idle mode
                        FL.evt = 0; FL.watch = 0; F_DIRTY = true; F_LAST_TS = 0;
                        // Initial dirty frame draws full composite
                        fieldLoop(2000);
                        out.initFull = draws.filter(function(d) { return d.argc === 3; }).length;
                        draws = [];
                        // Simulate 60fps timestamps over 500ms in idle mode (30 frames)
                        for (var f = 1; f <= 30; f++) {
                            fieldLoop(2000 + f * (1000 / 60));
                        }
                        out.idleTotal = draws.length;
                        out.idleFull = draws.filter(function(d) { return d.argc === 3; }).length;
                        out.idleStrip = draws.filter(function(d) { return d.argc === 9; }).length;
                        out.idleFirstStripArgs = draws.length ? draws[0].args : null;

                        // Immediate redraw on evt toggle even 10ms after F_LAST_TS
                        draws = [];
                        document.querySelector('#fbar .tb[data-l="evt"]').click();
                        fieldLoop(F_LAST_TS + 10);
                        out.afterEvtToggleFull = draws.filter(function(d) { return d.argc === 3; }).length;

                        // Immediate redraw on watch toggle even 10ms after F_LAST_TS
                        document.querySelector('#fbar .tb[data-l="evt"]').click();
                        fieldLoop(F_LAST_TS + 10);
                        draws = [];
                        document.querySelector('#fbar .tb[data-l="watch"]').click();
                        fieldLoop(F_LAST_TS + 10);
                        out.afterWatchToggleFull = draws.filter(function(d) { return d.argc === 3; }).length;
                        document.querySelector('#fbar .tb[data-l="watch"]').click();
                        fieldLoop(F_LAST_TS + 10);

                        // tmSet(720) -> immediate full composite on next rAF (+10ms)
                        tmSet(720);
                        draws = [];
                        fieldLoop(F_LAST_TS + 10);
                        out.afterTmSetFull = draws.filter(function(d) { return d.argc === 3; }).length;

                        // Idle repaint while TM.on at -12H (ty > 4): must preserve dim mask on y=0..2
                        draws = []; fills = [];
                        fieldLoop(F_LAST_TS + 130);
                        out.tmMidIdleStrip = draws.filter(function(d) { return d.argc === 9; }).length;
                        out.tmMidIdleDim = fills.filter(function(r) { return r.style.indexOf('0.72') >= 0 && r.y === 0 && r.h === 2; }).length;

                        // Idle repaint while TM.on near NOW (0 <= ty < 2): must preserve cyan line on y=ty..2
                        TM.t = F.t1 - 60;
                        fieldLoop(F_LAST_TS + 10);
                        draws = []; fills = [];
                        fieldLoop(F_LAST_TS + 130);
                        out.tmNearIdleStrip = draws.filter(function(d) { return d.argc === 9; }).length;
                        out.tmNearIdleLine = fills.filter(function(r) { return r.style.indexOf('0.9') >= 0 && r.y >= 0 && r.y < 2 && r.h > 0 && r.y + r.h <= 2.01; }).length;

                        // tmLive() -> immediate full composite on next rAF (+10ms)
                        draws = [];
                        tmLive();
                        fieldLoop(F_LAST_TS + 10);
                        out.afterTmLiveFull = draws.filter(function(d) { return d.argc === 3; }).length;

                        // Direct fieldLoop() without ts -> bypasses pacing and runs full composite
                        draws = [];
                        fieldLoop();
                        out.directFull = draws.filter(function(d) { return d.argc === 3; }).length;
                    } finally {
                        ctx.drawImage = origDraw;
                        ctx.fillRect = origFill;
                        window.requestAnimationFrame = origRaf;
                        window.cancelAnimationFrame = origCaf;
                        FL.evt = 1; FL.watch = 1;
                    }
                    return out;
                }"""
            )
            fw = page.evaluate("FW")
            self.assertEqual(idle_and_ctrl["initFull"], 1)
            # Over 500ms at 125ms pacing: ~4 strip blits, 0 full blits
            self.assertGreaterEqual(idle_and_ctrl["idleTotal"], 3)
            self.assertLessEqual(idle_and_ctrl["idleTotal"], 5)
            self.assertEqual(idle_and_ctrl["idleFull"], 0)
            self.assertEqual(idle_and_ctrl["idleStrip"], idle_and_ctrl["idleTotal"])
            self.assertEqual(idle_and_ctrl["idleFirstStripArgs"][:4], [0, 0, fw, 2])
            self.assertEqual(idle_and_ctrl["idleFirstStripArgs"][4:], [0, 0, fw, 2])

            self.assertEqual(idle_and_ctrl["afterEvtToggleFull"], 1)
            self.assertEqual(idle_and_ctrl["afterWatchToggleFull"], 1)
            self.assertEqual(idle_and_ctrl["afterTmSetFull"], 1)
            self.assertEqual(idle_and_ctrl["tmMidIdleStrip"], 1)
            self.assertEqual(idle_and_ctrl["tmMidIdleDim"], 1)
            self.assertEqual(idle_and_ctrl["tmNearIdleStrip"], 1)
            self.assertEqual(idle_and_ctrl["tmNearIdleLine"], 1)
            self.assertEqual(idle_and_ctrl["afterTmLiveFull"], 1)
            self.assertEqual(idle_and_ctrl["directFull"], 1)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_emitter_label_bounds_priority_flip_and_collision_avoidance(self):
        now = int(time.time())
        mins = 1440
        # 7 live co-channel 2.4 GHz APs on ch 6 (2437 MHz), all active at NOW (lm = mins - 1).
        # Watched AP has lower activity count than the 6 non-watched APs so we can verify
        # watched-first priority + descending actCnt ordering + 6-slot collision cap.
        keys = [
            {
                "k": "w:co:01",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "COCHAN-AP-1-HIGHEST",
                "row": " " * 200 + "S" * 1240,
            },
            {
                "k": "w:co:02",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "COCHAN-AP-2",
                "row": " " * 300 + "S" * 1140,
            },
            {
                "k": "w:co:03",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "COCHAN-AP-3",
                "row": " " * 400 + "S" * 1040,
            },
            {
                "k": "w:co:04",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "COCHAN-AP-4",
                "row": " " * 500 + "S" * 940,
            },
            {
                "k": "w:co:05",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "COCHAN-AP-5",
                "row": " " * 600 + "S" * 840,
            },
            {
                "k": "w:co:06",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "COCHAN-AP-6-DROPPED",
                "row": " " * 700 + "S" * 740,
            },
            {
                "k": "w:co:watch",
                "kind": "wifi",
                "mhz": 2437.0,
                "label": "WATCHED-LOW-ACT",
                "row": " " * 1400 + "S" * 40,
            },
            # Two live co-channel upper 5 GHz ch 165 (5825 MHz) APs near right edge
            {
                "k": "w:hi:01",
                "kind": "wifi",
                "mhz": 5825.0,
                "label": "CH165-UPPER-5G-AP1",
                "row": " " * 250 + "W" * 1190,
            },
            {
                "k": "w:hi:02",
                "kind": "wifi",
                "mhz": 5825.0,
                "label": "CH165-UPPER-5G-AP2",
                "row": " " * 350 + "W" * 1090,
            },
            # Bottom-edge emitter only active 24h ago (lm = 0)
            {
                "k": "c:old",
                "kind": "lte",
                "mhz": 746.0,
                "label": "OLD-24H-EDGE-LTE",
                "row": "S" + " " * (mins - 1),
            },
        ]
        field_data = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": keys,
            "evts": [],
            "watch": ["w:co:watch"],
        }
        page, errors = self._open_field_page(field_data)
        try:
            res = page.evaluate(
                """() => {
                    var calls = [];
                    var orig = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                        var tw = this.measureText(String(text)).width;
                        calls.push({
                            text: String(text),
                            x: x,
                            y: y,
                            w: tw,
                            fillStyle: this.fillStyle
                        });
                        return orig.apply(this, arguments);
                    };
                    try {
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillText = orig;
                    }
                    return {
                        calls: calls,
                        FW: FW,
                        FH: FH,
                        fx5825: fX(5825)
                    };
                }"""
            )
            fw = res["FW"]
            fh = res["FH"]
            fx5825 = res["fx5825"]

            emitter_labels = [
                c for c in res["calls"] if "200, 52, 134" in c["fillStyle"] or "200,52,134" in c["fillStyle"]
            ]
            by_text = {c["text"]: c for c in emitter_labels}

            # 1. Watched emitter gets priority at top slot (y == 32), clearing top ruler (ry < 20)
            self.assertIn("WATCHED-LOW-ACT", by_text)
            self.assertEqual(by_text["WATCHED-LOW-ACT"]["y"], 32)

            # 2. Top 5 co-channel LABMAX emitters stack below watched in descending actCnt order
            expected_cochan = [
                ("WATCHED-LOW-ACT", 32),
                ("COCHAN-AP-1-HIGHES", 47),
                ("COCHAN-AP-2", 62),
                ("COCHAN-AP-3", 77),
                ("COCHAN-AP-4", 92),
                ("COCHAN-AP-5", 107),
            ]
            for lbl, expected_y in expected_cochan:
                self.assertIn(lbl, by_text, f"Expected emitter label {lbl} to be drawn")
                self.assertEqual(
                    by_text[lbl]["y"],
                    expected_y,
                    f"Expected {lbl} at y={expected_y}, got {by_text[lbl]['y']}",
                )
            # 7th co-channel non-watched AP exceeds 6-slot cap and is skipped
            self.assertNotIn("COCHAN-AP-6-DROPPE", by_text)

            # 3. Upper 5 GHz ch 165 labels flip left of column and stay inside FW - 66
            for hi_lbl in ("CH165-UPPER-5G-AP1", "CH165-UPPER-5G-AP2"):
                self.assertIn(hi_lbl, by_text)
                item = by_text[hi_lbl]
                self.assertGreaterEqual(item["x"], 4)
                self.assertLessEqual(item["x"] + item["w"], fw - 66 + 0.01)
                self.assertLess(item["x"], fx5825)
            self.assertEqual(by_text["CH165-UPPER-5G-AP1"]["y"], 32)
            self.assertEqual(by_text["CH165-UPPER-5G-AP2"]["y"], 47)

            # 4. Bottom-edge emitter clamps to FH - 6
            self.assertIn("OLD-24H-EDGE-LTE", by_text)
            self.assertLessEqual(by_text["OLD-24H-EDGE-LTE"]["y"], fh - 6)
            self.assertGreaterEqual(by_text["OLD-24H-EDGE-LTE"]["y"], 32)

            # 5. All emitter labels clear top ruler, bottom edge, right time axis,
            #    and have mutually non-overlapping bounding boxes
            boxes = []
            for item in emitter_labels:
                self.assertGreaterEqual(item["y"], 32)
                self.assertLessEqual(item["y"], fh - 6)
                self.assertGreaterEqual(item["x"], 4)
                self.assertLessEqual(item["x"] + item["w"], fw - 66 + 0.01)
                boxes.append(
                    (
                        item["text"],
                        item["x"] - 2,
                        item["y"] - 12,
                        item["x"] + item["w"] + 2,
                        item["y"] + 3,
                    )
                )
            for idx_a in range(len(boxes)):
                name_a, ax0, ay0, ax1, ay1 = boxes[idx_a]
                for idx_b in range(idx_a + 1, len(boxes)):
                    name_b, bx0, by0, bx1, by1 = boxes[idx_b]
                    overlaps = ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0
                    self.assertFalse(
                        overlaps,
                        f"Bounding boxes overlap: {name_a} {(ax0, ay0, ax1, ay1)} vs {name_b} {(bx0, by0, bx1, by1)}",
                    )

            # 6. Narrow viewport and measureText()==0 fallback clamp safely to x >= 4
            narrow_res = page.evaluate(
                """() => {
                    var origFW = FW, origFH = FH;
                    var origFill = CanvasRenderingContext2D.prototype.fillText;
                    var origMeasure = CanvasRenderingContext2D.prototype.measureText;
                    var calls = [];
                    CanvasRenderingContext2D.prototype.measureText = function() {
                        return {width: 0};
                    };
                    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                        calls.push({text: String(text), x: x, y: y, fillStyle: this.fillStyle});
                        return origFill.apply(this, arguments);
                    };
                    try {
                        FW = 140; FH = 300;
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillText = origFill;
                        CanvasRenderingContext2D.prototype.measureText = origMeasure;
                        FW = origFW; FH = origFH;
                        buildField();
                    }
                    return calls;
                }"""
            )
            narrow_emitters = [
                c for c in narrow_res if "200, 52, 134" in c["fillStyle"] or "200,52,134" in c["fillStyle"]
            ]
            self.assertGreater(len(narrow_emitters), 0)
            for item in narrow_emitters:
                self.assertGreaterEqual(item["x"], 4)
                self.assertGreaterEqual(item["y"], 32)
                self.assertLessEqual(item["y"], 300 - 6)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_bidirectional_label_slots_watched_density_and_tick_clamping(self):
        now = int(time.time())
        mins = 1440
        keys = []
        watch = []

        # 5 emitters clustered near -24H (lm = 0) on 2437 MHz: 2 watched + 3 non-watched
        for idx in range(5):
            k = f"w:old24:{idx:02d}"
            keys.append(
                {
                    "k": k,
                    "kind": "wifi",
                    "mhz": 2437.0,
                    "label": f"OLD24H-AP-{idx + 1}",
                    "row": "S" + " " * (mins - 1),
                }
            )
            if idx < 2:
                watch.append(k)

        # 7 watched emitters at 5180 MHz active at NOW (lm = mins - 1)
        for idx in range(7):
            k = f"w:5180:{idx:02d}"
            keys.append(
                {
                    "k": k,
                    "kind": "wifi",
                    "mhz": 5180.0,
                    "label": f"WATCH-5180-{idx + 1}",
                    "row": " " * (mins - 40) + "W" * 40,
                }
            )
            watch.append(k)

        field_data = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": keys,
            "evts": [],
            "watch": watch,
        }
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_data),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html",
                wait_until="domcontentloaded",
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "typeof F !== 'undefined' && F !== null && FIMG !== null"
            )
            page.wait_for_timeout(150)

            res = page.evaluate(
                """() => {
                    var calls = [];
                    var orig = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                        var tw = this.measureText(String(text)).width;
                        calls.push({
                            text: String(text),
                            x: x,
                            y: y,
                            w: tw,
                            fillStyle: this.fillStyle
                        });
                        return orig.apply(this, arguments);
                    };
                    try {
                        buildField();
                    } finally {
                        CanvasRenderingContext2D.prototype.fillText = orig;
                    }
                    return {calls: calls, FW: FW, FH: FH};
                }"""
            )
            fw = res["FW"]
            fh = res["FH"]

            # 1. Verify frequency ticks: 5.88G stays inside [2, FW], zero tick overlaps
            ticks = [c for c in res["calls"] if c["y"] == 15]
            tick_by_text = {c["text"]: c for c in ticks}
            self.assertIn("5.88G", tick_by_text)
            self.assertIn("5.79G", tick_by_text)
            for tk in ticks:
                self.assertGreaterEqual(tk["x"], 2, f"Tick {tk['text']} left clipped: {tk}")
                self.assertLessEqual(
                    tk["x"] + tk["w"],
                    fw + 0.01,
                    f"Tick {tk['text']} right clipped past FW={fw}: {tk}",
                )
            ticks_sorted = sorted(ticks, key=lambda c: c["x"])
            for idx_t in range(len(ticks_sorted) - 1):
                a = ticks_sorted[idx_t]
                b = ticks_sorted[idx_t + 1]
                self.assertLessEqual(
                    a["x"] + a["w"],
                    b["x"] + 0.01,
                    f"Frequency ticks overlap: {a} vs {b}",
                )

            # 2. Verify all 5 -24H emitters and all 7 watched 5180 MHz emitters are drawn
            #    with zero bounding-box overlaps
            emitter_labels = [
                c for c in res["calls"]
                if "200, 52, 134" in c["fillStyle"] or "200,52,134" in c["fillStyle"]
            ]
            by_text = {c["text"]: c for c in emitter_labels}
            for idx in range(5):
                lbl = f"OLD24H-AP-{idx + 1}"
                self.assertIn(lbl, by_text, f"Missing -24H emitter label {lbl}")
            for idx in range(7):
                lbl = f"WATCH-5180-{idx + 1}"
                self.assertIn(lbl, by_text, f"Missing watched 5180 MHz label {lbl}")

            boxes = []
            for item in emitter_labels:
                self.assertGreaterEqual(item["y"], 32)
                self.assertLessEqual(item["y"], fh - 6)
                self.assertGreaterEqual(item["x"], 4)
                self.assertLessEqual(item["x"] + item["w"], fw - 66 + 0.01)
                boxes.append(
                    (
                        item["text"],
                        item["x"] - 2,
                        item["y"] - 12,
                        item["x"] + item["w"] + 2,
                        item["y"] + 3,
                    )
                )
            for idx_a in range(len(boxes)):
                name_a, ax0, ay0, ax1, ay1 = boxes[idx_a]
                for idx_b in range(idx_a + 1, len(boxes)):
                    name_b, bx0, by0, bx1, by1 = boxes[idx_b]
                    overlaps = ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0
                    self.assertFalse(
                        overlaps,
                        f"Emitter labels overlap: {name_a} {(ax0, ay0, ax1, ay1)} vs {name_b} {(bx0, by0, bx1, by1)}",
                    )

            # 3. Verify narrow viewports keep all drawn ticks clamped and non-overlapping
            for narrow_w in (600, 360):
                narrow_ticks = page.evaluate(
                    """(w) => {
                        var origFW = FW, origFH = FH;
                        var origFill = CanvasRenderingContext2D.prototype.fillText;
                        var calls = [];
                        CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                            if (y === 15) {
                                calls.push({
                                    text: String(text),
                                    x: x,
                                    y: y,
                                    w: this.measureText(String(text)).width
                                });
                            }
                            return origFill.apply(this, arguments);
                        };
                        try {
                            FW = w;
                            buildField();
                        } finally {
                            CanvasRenderingContext2D.prototype.fillText = origFill;
                            FW = origFW; FH = origFH;
                            buildField();
                        }
                        return calls;
                    }""",
                    narrow_w,
                )
                self.assertGreater(len(narrow_ticks), 0)
                for tk in narrow_ticks:
                    self.assertGreaterEqual(tk["x"], 2)
                    self.assertLessEqual(tk["x"] + tk["w"], narrow_w + 0.01)
                narrow_sorted = sorted(narrow_ticks, key=lambda c: c["x"])
                for idx_t in range(len(narrow_sorted) - 1):
                    a = narrow_sorted[idx_t]
                    b = narrow_sorted[idx_t + 1]
                    self.assertLessEqual(
                        a["x"] + a["w"],
                        b["x"] + 0.01,
                        f"Narrow FW={narrow_w} ticks overlap: {a} vs {b}",
                    )

            # 4. Verify extreme watched density uses both horizontal sides and skips
            #    unplaceable labels instead of drawing overlapping text, while preserving F_WATCH_PTS
            dense_res = page.evaluate(
                """() => {
                    var origF = F, origFW = FW, origFH = FH;
                    var origFill = CanvasRenderingContext2D.prototype.fillText;
                    var calls = [];
                    var denseKeys = [];
                    var denseWatch = [];
                    var row = new Array(1401).join(" ") + new Array(41).join("W");
                    for (var i = 0; i < 20; i++) {
                        var k = "w:dense:" + i;
                        denseKeys.push({k: k, kind: "wifi", mhz: 5180.0, label: "DENSE-WATCH-" + i, row: row});
                        denseWatch.push(k);
                    }
                    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                        if (String(this.fillStyle).indexOf("200") !== -1) {
                            calls.push({
                                text: String(text),
                                x: x,
                                y: y,
                                w: this.measureText(String(text)).width
                            });
                        }
                        return origFill.apply(this, arguments);
                    };
                    var watchPtsLen = 0, fx5180 = 0;
                    try {
                        F = {t0: origF.t0, t1: origF.t1, mins: 1440, keys: denseKeys, evts: [], watch: denseWatch};
                        FW = 1178; FH = 140;
                        fx5180 = fX(5180);
                        buildField();
                        watchPtsLen = F_WATCH_PTS.length;
                    } finally {
                        CanvasRenderingContext2D.prototype.fillText = origFill;
                        F = origF; FW = origFW; FH = origFH;
                        buildField();
                    }
                    return {calls: calls, watchPtsLen: watchPtsLen, fx5180: fx5180};
                }"""
            )
            dense_calls = dense_res["calls"]
            fx5180 = dense_res["fx5180"]
            self.assertEqual(dense_res["watchPtsLen"], 20)
            self.assertGreater(len(dense_calls), 7, "Expected opposite-side placement for watched labels")
            self.assertLess(len(dense_calls), 20, "Expected unplaceable watched labels to be skipped")
            has_right = any(c["x"] > fx5180 for c in dense_calls)
            has_left = any(c["x"] + c["w"] < fx5180 for c in dense_calls)
            self.assertTrue(has_right and has_left, "Expected watched labels on both sides of 5180 MHz column")
            for idx_a in range(len(dense_calls)):
                a = dense_calls[idx_a]
                ax0, ay0, ax1, ay1 = a["x"] - 2, a["y"] - 12, a["x"] + a["w"] + 2, a["y"] + 3
                for idx_b in range(idx_a + 1, len(dense_calls)):
                    b = dense_calls[idx_b]
                    bx0, by0, bx1, by1 = b["x"] - 2, b["y"] - 12, b["x"] + b["w"] + 2, b["y"] + 3
                    overlaps = ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0
                    self.assertFalse(overlaps, f"Dense watched labels overlap: {a} vs {b}")

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_negative_clock_skew_pulse_phase_and_layer_toggles_keep_loop_alive(self):
        for offset_s in (1.5, 5.0):
            with self.subTest(offset_s=offset_s):
                page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                prov_payload = _make_mock_field_prov()

                def _route_api(route):
                    url = route.request.url
                    if "/api/field_prov" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(prov_payload),
                        )
                    elif "/api/field" in url:
                        payload = _make_mock_field()
                        server_now = time.time() + offset_s
                        payload["t1"] = server_now
                        payload["t0"] = server_now - payload["mins"] * 60
                        payload["evts"] = [
                            {"t": server_now - 300 * 60, "mhz": 2462.0, "kind": "deauth"},
                            {"t": server_now, "mhz": 1805.0, "kind": "sib_change"},
                        ]
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(payload),
                        )
                    else:
                        route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", _route_api)
                try:
                    page.goto(
                        f"http://127.0.0.1:{self.port}/index.html",
                        wait_until="domcontentloaded",
                    )
                    page.evaluate(
                        "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
                    )
                    page.evaluate("setView('field');")
                    page.wait_for_function(
                        "typeof F !== 'undefined' && F !== null && FIMG !== null"
                    )
                    page.wait_for_timeout(250)

                    self.assertEqual(
                        errors,
                        [],
                        f"Expected zero pageerror exceptions with +{offset_s}s server skew, got: {errors}",
                    )

                    # Verify pulse event is active, FRAF is alive, and ctx.arc radii are all positive & finite
                    state = page.evaluate(
                        """() => {
                            var c = document.getElementById('field');
                            var ctx = c.getContext('2d');
                            var origArc = ctx.arc;
                            var radii = [];
                            ctx.arc = function(x, y, r) {
                                radii.push(r);
                                return origArc.apply(this, arguments);
                            };
                            try {
                                fieldLoop();
                            } finally {
                                ctx.arc = origArc;
                            }
                            return {
                                fraf: FRAF,
                                pulseLen: F_PULSE_EVTS.length,
                                skewDelta: F_PULSE_EVTS.length ? (F_PULSE_EVTS[0].t - Date.now() / 1000) : 0,
                                radii: radii
                            };
                        }"""
                    )
                    self.assertGreater(state["fraf"], 0, "FRAF must stay active under negative clock skew")
                    self.assertEqual(state["pulseLen"], 1)
                    self.assertGreater(state["skewDelta"], 0.85, "Event timestamp must remain ahead of browser clock")
                    self.assertGreaterEqual(len(state["radii"]), 3)
                    for rad in state["radii"]:
                        self.assertTrue(
                            isinstance(rad, (int, float)) and rad > 0,
                            f"Expected finite positive arc radius, got {rad!r}",
                        )

                    # Verify edge cases: multi-hour negative skew and non-finite pe.t fall back safely
                    edge_res = page.evaluate(
                        """() => {
                            var origPulse = F_PULSE_EVTS.slice();
                            var c = document.getElementById('field');
                            var ctx = c.getContext('2d');
                            var origArc = ctx.arc;
                            var radii = [];
                            ctx.arc = function(x, y, r) {
                                radii.push(r);
                                return origArc.apply(this, arguments);
                            };
                            try {
                                F_PULSE_EVTS = [
                                    {x: 100, y: 100, t: Date.now() / 1000 + 7201.5},
                                    {x: 120, y: 100, t: NaN},
                                    {x: 140, y: 100, t: undefined},
                                    {x: 160, y: 100, t: Infinity}
                                ];
                                fieldLoop();
                            } finally {
                                F_PULSE_EVTS = origPulse;
                                ctx.arc = origArc;
                            }
                            return {fraf: FRAF, radii: radii};
                        }"""
                    )
                    self.assertGreater(edge_res["fraf"], 0)
                    for rad in edge_res["radii"]:
                        self.assertTrue(
                            isinstance(rad, (int, float)) and rad > 0,
                            f"Expected finite positive arc radius for edge cases, got {rad!r}",
                        )
                    # Non-finite pe.t entries fall back to ph=0 -> r=5 -> r*1.6 = 8.0
                    self.assertGreaterEqual(edge_res["radii"].count(8.0), 3)

                    # Verify layer toggles work and restart fieldLoop if FRAF was stopped
                    for layer in ("evt", "watch", "wifi", "lte"):
                        before = page.evaluate(f"FL['{layer}']")
                        page.evaluate("stopFieldLoop();")
                        self.assertEqual(page.evaluate("FRAF"), 0)
                        page.click(f'#fbar .tb[data-l="{layer}"]')
                        page.wait_for_timeout(50)
                        after = page.evaluate(f"({{val: FL['{layer}'], fraf: FRAF}})")
                        self.assertNotEqual(after["val"], before)
                        self.assertGreater(
                            after["fraf"],
                            0,
                            f"Clicking {layer} toggle must restart FRAF via startFieldLoop()",
                        )
                        # Restore toggle back to original state
                        page.click(f'#fbar .tb[data-l="{layer}"]')
                        page.wait_for_timeout(50)
                        self.assertEqual(page.evaluate(f"FL['{layer}']"), before)

                    self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
                finally:
                    page.close()

    def test_security_event_marker_tiers_click_inspection_toggle_and_shift_report(self):
        now = int(time.time())
        mins = 1440
        field_payload = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": [
                {
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "kind": "wifi",
                    "mhz": 2437.0,
                    "label": "CORP-2G",
                    "row": " " * 300 + "S" * 1140,
                }
            ],
            "evts": [
                # High-severity EVIL_TWIN on a transient emitter NOT in F.keys
                {
                    "t": now - 180 * 60,
                    "mhz": 5240.0,
                    "rule": "EVIL_TWIN",
                    "layer": "wifi",
                    "k": "w:aa:bb:cc:dd:ee:99",
                    "detail": "CorpWiFi: aa:bb:cc:dd:ee:99@5240 vs aa:bb:cc:dd:ee:88@5240",
                },
                # Weak-cipher CIPHER_OPEN alert
                {
                    "t": now - 360 * 60,
                    "mhz": 2462.0,
                    "rule": "CIPHER_OPEN",
                    "layer": "wifi",
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "detail": "GuestOpen aa:bb:cc:dd:ee:01",
                },
                # Additional CIPHER_* rules for Shift Report verification
                {
                    "t": now - 420 * 60,
                    "mhz": 5180.0,
                    "rule": "CIPHER_WPA-PSK",
                    "layer": "wifi",
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "detail": "LegacyWPA aa:bb:cc:dd:ee:01",
                },
                {
                    "t": now - 480 * 60,
                    "mhz": 5745.0,
                    "rule": "CIPHER_?",
                    "layer": "wifi",
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "detail": "MysteryAP aa:bb:cc:dd:ee:01",
                },
                # Routine discovery NEW_BSSID marker
                {
                    "t": now - 540 * 60,
                    "mhz": 2412.0,
                    "rule": "NEW_BSSID",
                    "layer": "wifi",
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "detail": "aa:bb:cc:dd:ee:01",
                },
                # Legacy LTE CELL_RECONFIG without emitter key k
                {
                    "t": now - 240 * 60,
                    "mhz": 746.0,
                    "rule": "CELL_RECONFIG",
                    "layer": "lte",
                    "detail": "PCI 101 n100",
                },
            ],
            "watch": [],
        }
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        contact_requests = []

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            elif "/api/contact" in url:
                contact_requests.append(url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "key": "w:aa:bb:cc:dd:ee:99",
                            "hist": [[now - 120, -58]],
                            "facts": {
                                "bssid": "aa:bb:cc:dd:ee:99",
                                "ssid": "CorpWiFi",
                                "chan": 48,
                                "mhz": 5240,
                                "rssi": -58,
                                "cipher": "WPA2",
                                "vendor": "RogueVendor",
                                "first": now - 300,
                                "last": now - 60,
                            },
                            "note": "",
                            "watch": False,
                            "active_days_7d": 1,
                        }
                    ),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "typeof F !== 'undefined' && F !== null && FIMG !== null && F_EVT_PTS.length === 6"
            )
            page.wait_for_timeout(150)

            # 1. Verify F_EVT_PTS preserved rule, k, and detail metadata
            pts_meta = page.evaluate(
                "F_EVT_PTS.map(function(p){ return {rule: p.rule, k: p.k, detail: p.detail, x: Math.round(p.x), y: Math.round(p.y)}; })"
            )
            by_rule = {p["rule"]: p for p in pts_meta}
            self.assertEqual(by_rule["EVIL_TWIN"]["k"], "w:aa:bb:cc:dd:ee:99")
            self.assertIn("CorpWiFi:", by_rule["EVIL_TWIN"]["detail"])
            self.assertEqual(by_rule["CELL_RECONFIG"]["k"], "")
            self.assertEqual(by_rule["CELL_RECONFIG"]["detail"], "PCI 101 n100")

            # 2. Verify distinct pixel styling for high-severity (red), weak-cipher (amber), and routine (magenta)
            def _sample_px(pt):
                return page.evaluate(
                    """(p) => {
                        var ctx = document.getElementById('field').getContext('2d');
                        return Array.from(ctx.getImageData(p.x, p.y, 1, 1).data);
                    }""",
                    pt,
                )

            px_evil = _sample_px(by_rule["EVIL_TWIN"])
            px_cipher = _sample_px(by_rule["CIPHER_OPEN"])
            px_info = _sample_px(by_rule["NEW_BSSID"])

            # High-severity red: high R, low G, low B
            self.assertGreater(px_evil[0], 200, f"Expected red EVIL_TWIN pixel, got {px_evil}")
            self.assertLess(px_evil[1], 80, f"Expected red EVIL_TWIN pixel, got {px_evil}")
            self.assertLess(px_evil[2], 80, f"Expected red EVIL_TWIN pixel, got {px_evil}")

            # Weak-cipher amber: high R, high G, low B
            self.assertGreater(px_cipher[0], 200, f"Expected amber CIPHER_OPEN pixel, got {px_cipher}")
            self.assertGreater(px_cipher[1], 140, f"Expected amber CIPHER_OPEN pixel, got {px_cipher}")
            self.assertLess(px_cipher[2], 50, f"Expected amber CIPHER_OPEN pixel, got {px_cipher}")

            # Routine magenta: high R, low G, high B
            self.assertGreater(px_info[0], 180, f"Expected magenta NEW_BSSID pixel, got {px_info}")
            self.assertLess(px_info[1], 60, f"Expected magenta NEW_BSSID pixel, got {px_info}")
            self.assertGreater(px_info[2], 90, f"Expected magenta NEW_BSSID pixel, got {px_info}")

            def _click_canvas_pt(pt):
                pos = page.evaluate(
                    """(p) => {
                        var r = document.getElementById('field').getBoundingClientRect();
                        return {x: r.left + p.x * (r.width / FW), y: r.top + p.y * (r.height / FH)};
                    }""",
                    pt,
                )
                page.mouse.click(pos["x"], pos["y"])

            # 3. Clicking transient EVIL_TWIN marker opens contact drawer & shows event detail instead of NO EMITTER
            _click_canvas_pt(by_rule["EVIL_TWIN"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            drawer_text = page.evaluate("document.getElementById('dwB').textContent")
            toast_text = page.evaluate("document.getElementById('toast').textContent")
            self.assertTrue(any("w%3Aaa%3Abb%3Acc%3Add%3Aee%3A99" in u for u in contact_requests))
            self.assertIn("EVIL_TWIN", drawer_text)
            self.assertIn("CorpWiFi", drawer_text)
            self.assertIn("EVIL_TWIN", toast_text)
            self.assertNotIn("NO EMITTER", toast_text)

            # Close drawer before clicking legacy LTE marker
            page.evaluate("document.getElementById('drawer').style.display = 'none';")

            # 4. Clicking legacy CELL_RECONFIG marker without k shows informative event toast (no drawer, no NO EMITTER)
            _click_canvas_pt(by_rule["CELL_RECONFIG"])
            page.wait_for_timeout(80)
            lte_toast = page.evaluate("document.getElementById('toast').textContent")
            drawer_disp = page.evaluate("document.getElementById('drawer').style.display")
            self.assertEqual(drawer_disp, "none")
            self.assertIn("CELL_RECONFIG", lte_toast)
            self.assertIn("746 MHZ", lte_toast)
            self.assertIn("MIN AGO", lte_toast)
            self.assertIn("PCI 101 n100", lte_toast)
            self.assertNotIn("NO EMITTER", lte_toast)

            # 5. Turning EVENTS toggle OFF hides markers AND disables marker click hit-testing
            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(120)
            px_evil_off = _sample_px(by_rule["EVIL_TWIN"])
            self.assertLess(px_evil_off[0], 25, f"Expected EVIL_TWIN hidden when EVENTS off, got {px_evil_off}")
            _click_canvas_pt(by_rule["EVIL_TWIN"])
            page.wait_for_timeout(80)
            off_toast = page.evaluate("document.getElementById('toast').textContent")
            self.assertIn("NO EMITTER", off_toast)

            # Toggle EVENTS back ON
            page.click('#fbar .tb[data-l="evt"]')
            page.wait_for_timeout(120)
            px_evil_on = _sample_px(by_rule["EVIL_TWIN"])
            self.assertGreater(px_evil_on[0], 200)

            # 6. Shift Report displays EVIL_TWIN and CIPHER_* counts under FIELD events 24h
            page.evaluate("openReport();")
            rep_text = page.evaluate("document.getElementById('repB').textContent")
            self.assertIn("FIELD events 24h: 6", rep_text)
            self.assertIn("EVIL_TWIN: 1", rep_text)
            self.assertIn("CIPHER_OPEN: 1", rep_text)
            self.assertIn("CIPHER_WPA-PSK: 1", rep_text)
            self.assertIn("CIPHER_?: 1", rep_text)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_radio_layer_filters_overlays_normalizes_watch_keys_and_drops_to_idle(self):
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        prov_payload = _make_mock_field_prov()
        now = int(time.time())
        mins = 1440

        # Build a payload with >12 active emitters so LABMAX does NOT automatically include
        # the watched Wi-Fi emitter (only forced label via watchSet[vke.k] will draw it),
        # plus an uppercase w: watch key and both Wi-Fi & LTE events/pulses.
        keys = []
        for idx in range(14):
            keys.append(
                {
                    "k": f"w:10:00:00:00:00:{idx:02x}",
                    "kind": "wifi",
                    "mhz": 2412.0 + (idx % 3) * 25.0,
                    "label": f"BUSY-AP-{idx:02d}",
                    "row": "S" * mins,
                }
            )
        # Low-activity watched Wi-Fi emitter (must still get watch ring & forced label via uppercase watch key)
        keys.append(
            {
                "k": "w:aa:bb:cc:dd:ee:01",
                "kind": "wifi",
                "mhz": 5180.0,
                "label": "WATCHED-WIFI-5G",
                "row": " " * (mins - 5) + "S" * 5,
            }
        )
        # Watched LTE emitter
        keys.append(
            {
                "k": "L:202:1950",
                "kind": "lte",
                "mhz": 2110.0,
                "label": "PCI 202 WATCH",
                "row": " " * (mins - 5) + "Y" * 5,
            }
        )
        field_payload = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": keys,
            "evts": [
                {"t": now - 300 * 60, "mhz": 2437.0, "rule": "NEW_BSSID", "layer": "wifi"},
                {"t": now - 60, "mhz": 5180.0, "rule": "WATCHLIST_SEEN", "layer": "wifi"},
                {"t": now - 240 * 60, "mhz": 2110.0, "rule": "NEW_CELL", "layer": "lte"},
                {"t": now - 90, "mhz": 2110.0, "rule": "CELL_RECONFIG"},
            ],
            "watch": ["w:AA:BB:CC:DD:EE:01", "L:202:1950"],
        }

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html",
                wait_until="domcontentloaded",
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "typeof F !== 'undefined' && F !== null && FIMG !== null"
            )

            res = page.evaluate(
                """() => {
                    stopFieldLoop();
                    var origRaf = window.requestAnimationFrame;
                    var origCaf = window.cancelAnimationFrame;
                    window.requestAnimationFrame = function() { return 1; };
                    window.cancelAnimationFrame = function() {};
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var origDraw = ctx.drawImage;
                    var draws = [];
                    ctx.drawImage = function() {
                        draws.push({argc: arguments.length});
                        return origDraw.apply(this, arguments);
                    };

                    var labelsDrawn = [];
                    var origFillText = FIMG_CTX.fillText;
                    FIMG_CTX.fillText = function(txt) {
                        labelsDrawn.push(String(txt));
                        return origFillText.apply(this, arguments);
                    };

                    var out = {};
                    try {
                        // 1. Both layers enabled: uppercase w: watch key matches -> 2 watch pts, 4 evt pts, 2 pulse evts, forced label drawn
                        FL.wifi = 1; FL.lte = 1; FL.evt = 1; FL.watch = 1;
                        labelsDrawn = [];
                        buildField();
                        out.both = {
                            watchPts: F_WATCH_PTS.length,
                            evtPts: F_EVT_PTS.length,
                            pulseEvts: F_PULSE_EVTS.length,
                            hasWatchedWifiLabel: labelsDrawn.indexOf('WATCHED-WIFI-5G') >= 0,
                            hasWatchedLteLabel: labelsDrawn.indexOf('PCI 202 WATCH') >= 0
                        };

                        // 2. Hide Wi-Fi: only LTE watch/events/pulses remain
                        FL.wifi = 0; FL.lte = 1;
                        labelsDrawn = [];
                        buildField();
                        out.lteOnly = {
                            watchPts: F_WATCH_PTS.length,
                            evtPts: F_EVT_PTS.length,
                            pulseEvts: F_PULSE_EVTS.length,
                            hasWatchedWifiLabel: labelsDrawn.indexOf('WATCHED-WIFI-5G') >= 0,
                            hasWatchedLteLabel: labelsDrawn.indexOf('PCI 202 WATCH') >= 0
                        };

                        // 3. Hide LTE (Wi-Fi only): only Wi-Fi watch/events/pulses remain
                        FL.wifi = 1; FL.lte = 0;
                        labelsDrawn = [];
                        buildField();
                        out.wifiOnly = {
                            watchPts: F_WATCH_PTS.length,
                            evtPts: F_EVT_PTS.length,
                            pulseEvts: F_PULSE_EVTS.length,
                            hasWatchedWifiLabel: labelsDrawn.indexOf('WATCHED-WIFI-5G') >= 0,
                            hasWatchedLteLabel: labelsDrawn.indexOf('PCI 202 WATCH') >= 0
                        };

                        // 4. Hide both Wi-Fi and LTE (while FL.evt=1 and FL.watch=1):
                        //    overlays must be empty and fieldLoop() must drop to 125ms 2px scanline idle blits
                        FL.wifi = 0; FL.lte = 0;
                        buildField();
                        out.none = {
                            watchPts: F_WATCH_PTS.length,
                            evtPts: F_EVT_PTS.length,
                            pulseEvts: F_PULSE_EVTS.length
                        };
                        F_DIRTY = true; F_LAST_TS = 0;
                        draws = [];
                        fieldLoop(3000);
                        out.noneInitFull = draws.filter(function(d) { return d.argc === 3; }).length;
                        draws = [];
                        for (var f = 1; f <= 30; f++) {
                            fieldLoop(3000 + f * (1000 / 60));
                        }
                        out.noneIdleTotal = draws.length;
                        out.noneIdleFull = draws.filter(function(d) { return d.argc === 3; }).length;
                        out.noneIdleStrip = draws.filter(function(d) { return d.argc === 9; }).length;
                    } finally {
                        FIMG_CTX.fillText = origFillText;
                        ctx.drawImage = origDraw;
                        window.requestAnimationFrame = origRaf;
                        window.cancelAnimationFrame = origCaf;
                        FL.wifi = 1; FL.lte = 1; FL.evt = 1; FL.watch = 1;
                    }
                    return out;
                }"""
            )

            self.assertEqual(res["both"]["watchPts"], 2)
            self.assertEqual(res["both"]["evtPts"], 4)
            self.assertEqual(res["both"]["pulseEvts"], 2)
            self.assertTrue(res["both"]["hasWatchedWifiLabel"])
            self.assertTrue(res["both"]["hasWatchedLteLabel"])

            self.assertEqual(res["lteOnly"]["watchPts"], 1)
            self.assertEqual(res["lteOnly"]["evtPts"], 2)
            self.assertEqual(res["lteOnly"]["pulseEvts"], 1)
            self.assertFalse(res["lteOnly"]["hasWatchedWifiLabel"])
            self.assertTrue(res["lteOnly"]["hasWatchedLteLabel"])

            self.assertEqual(res["wifiOnly"]["watchPts"], 1)
            self.assertEqual(res["wifiOnly"]["evtPts"], 2)
            self.assertEqual(res["wifiOnly"]["pulseEvts"], 1)
            self.assertTrue(res["wifiOnly"]["hasWatchedWifiLabel"])
            self.assertFalse(res["wifiOnly"]["hasWatchedLteLabel"])

            self.assertEqual(res["none"], {"watchPts": 0, "evtPts": 0, "pulseEvts": 0})
            self.assertEqual(res["noneInitFull"], 1)
            # Over 500ms at 125ms idle pacing: ~4 strip blits, 0 full blits
            self.assertGreaterEqual(res["noneIdleTotal"], 3)
            self.assertLessEqual(res["noneIdleTotal"], 5)
            self.assertEqual(res["noneIdleFull"], 0)
            self.assertEqual(res["noneIdleStrip"], res["noneIdleTotal"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_symmetric_vertical_hit_testing_and_nearest_burst_selection(self):
        now = int(time.time())
        mins = 1440

        def _burst_row(mi, ch="S"):
            return (" " * mi) + ch + (" " * (mins - 1 - mi))

        field_data = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": [
                {
                    "k": "c:720",
                    "kind": "lte",
                    "mhz": 746.0,
                    "label": "PCI 720 B13",
                    "row": _burst_row(720, "S"),
                },
                {
                    "k": "w:720",
                    "kind": "wifi",
                    "mhz": 2437.0,
                    "label": "BURST-2G",
                    "row": _burst_row(720, "1"),
                },
                # Two emitters sharing the same frequency with vertically nearby 1-min bursts:
                # c:overlap_far is listed first in F.keys, c:overlap_near is listed second.
                {
                    "k": "c:overlap_far",
                    "kind": "lte",
                    "mhz": 1805.0,
                    "label": "PCI OVERLAP FAR",
                    "row": _burst_row(714, "Y"),
                },
                {
                    "k": "c:overlap_near",
                    "kind": "lte",
                    "mhz": 1805.0,
                    "label": "PCI OVERLAP NEAR",
                    "row": _burst_row(726, "Y"),
                },
                # Edge bursts at NOW (mi=1439) and -24H (mi=0)
                {
                    "k": "c:edge_now",
                    "kind": "lte",
                    "mhz": 1930.0,
                    "label": "PCI NOW",
                    "row": _burst_row(1439, "U"),
                },
                {
                    "k": "c:edge_old",
                    "kind": "lte",
                    "mhz": 1930.0,
                    "label": "PCI OLD",
                    "row": _burst_row(0, "U"),
                },
                # Truncated row shorter than F.mins (must not false-hit on NaN !== 32)
                {
                    "k": "w:short_row",
                    "kind": "wifi",
                    "mhz": 5180.0,
                    "label": "SHORT-ROW",
                    "row": " " * 100,
                },
            ],
            "evts": [],
            "watch": [],
        }

        page, errors = self._open_field_page(field_data)
        try:
            page.evaluate(
                """() => {
                    window._opened = [];
                    window._toasts = [];
                    window.openDrawer = function(k) { window._opened.push(k); };
                    window.toast = function(msg) { window._toasts.push(String(msg)); };
                }"""
            )

            def _click_canvas(mhz, py_offset_or_abs, is_abs_py=False, base_mi=720):
                pt = page.evaluate(
                    """(args) => {
                        var r = document.getElementById('field').getBoundingClientRect();
                        var py = args.isAbs ? args.yVal : (fY(args.mi) + args.yVal);
                        var cx = r.left + fX(args.mhz) * (r.width / FW);
                        var cy = r.top + py * (r.height / FH);
                        return {x: cx, y: cy, py: py};
                    }""",
                    {
                        "mhz": mhz,
                        "yVal": py_offset_or_abs,
                        "isAbs": is_abs_py,
                        "mi": base_mi,
                    },
                )
                before_open = page.evaluate("window._opened.length")
                before_toast = page.evaluate("window._toasts.length")
                page.mouse.click(pt["x"], pt["y"])
                res = page.evaluate(
                    """(args) => ({
                        opened: window._opened.slice(args.bo),
                        toasts: window._toasts.slice(args.bt)
                    })""",
                    {"bo": before_open, "bt": before_toast},
                )
                return res

            # 1. Symmetric vertical offsets (-8, -1, 0, +1, +8 px) hit 1-min LTE and Wi-Fi bursts
            for target_mhz, expected_key in [(746.0, "c:720"), (2437.0, "w:720")]:
                for dy in (-8, -1, 0, 1, 8):
                    res = _click_canvas(target_mhz, dy)
                    self.assertEqual(
                        res["opened"],
                        [expected_key],
                        f"Expected {expected_key} at mhz={target_mhz} dy={dy}px, got {res}",
                    )
                    self.assertEqual(res["toasts"], [])

            # 2. Top painted LTE pixel (y0 = (fY(720) - 1.1) | 0, pixel center y0 + 0.5) hits c:720
            top_lte_py = page.evaluate("(((fY(720) - 1.1) | 0) + 0.5)")
            res = _click_canvas(746.0, top_lte_py, is_abs_py=True)
            self.assertEqual(res["opened"], ["c:720"], f"Top LTE pixel miss: {res}")
            self.assertEqual(res["toasts"], [])

            # 3. Taps outside the 12px vertical radius miss and show NO EMITTER toast
            for target_mhz in (746.0, 2437.0):
                for dy in (-16, 16):
                    res = _click_canvas(target_mhz, dy)
                    self.assertEqual(
                        res["opened"],
                        [],
                        f"Expected miss at mhz={target_mhz} dy={dy}px, got {res}",
                    )
                    self.assertEqual(len(res["toasts"]), 1)
                    self.assertIn("NO EMITTER", res["toasts"][0])

            # 4. Nearer overlapping burst on same frequency wins over earlier F.keys entry
            res_near = _click_canvas(1805.0, -1, base_mi=726)
            self.assertEqual(res_near["opened"], ["c:overlap_near"])
            res_far = _click_canvas(1805.0, 1, base_mi=714)
            self.assertEqual(res_far["opened"], ["c:overlap_far"])

            # 5. Boundary taps near NOW (mi=1439) and -24H (mi=0) hit cleanly without errors
            res_now = _click_canvas(1930.0, 0, base_mi=1439)
            self.assertEqual(res_now["opened"], ["c:edge_now"])
            res_old = _click_canvas(1930.0, 0, base_mi=0)
            self.assertEqual(res_old["opened"], ["c:edge_old"])

            # 6. Truncated row shorter than F.mins must not false-hit beyond row.length
            res_short = _click_canvas(5180.0, 0, base_mi=720)
            self.assertEqual(res_short["opened"], [])
            self.assertEqual(len(res_short["toasts"]), 1)
            self.assertIn("NO EMITTER", res_short["toasts"][0])

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_tm_filters_future_rings_and_masks_now_scanline_in_both_branches(self):
        now = int(time.time())
        mins = 1440
        # Watched emitter active across the -360m cursor (mi=1000..1439 -> live y near 0, active at mi=1080)
        row_watch_active_across = " " * 1000 + "S" * 440
        # Watched emitter strictly future-only relative to -360m (mi=1200..1439 -> no sighting <= 1080)
        row_watch_future_only = " " * 1200 + "T" * 240
        # Watched emitter last active at -400m (mi=1039 -> y below ty at -360m, in past; also seen at mi=0)
        row_watch_past = "Y" + " " * 799 + "Y" * 240 + " " * 400
        # Watched emitter last active right at the -360m boundary (mi=1080 -> y ~= ty)
        row_watch_boundary = " " * 900 + "U" * 181 + " " * 359
        field_data = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": [
                {
                    "k": "w:active:watch",
                    "kind": "wifi",
                    "mhz": 2437.0,
                    "label": "ACTIVE-WATCH",
                    "row": row_watch_active_across,
                },
                {
                    "k": "w:future:watch",
                    "kind": "wifi",
                    "mhz": 2412.0,
                    "label": "FUTURE-ONLY-WATCH",
                    "row": row_watch_future_only,
                },
                {
                    "k": "w:past:watch",
                    "kind": "wifi",
                    "mhz": 5180.0,
                    "label": "PAST-WATCH",
                    "row": row_watch_past,
                },
                {
                    "k": "c:boundary:watch",
                    "kind": "lte",
                    "mhz": 1805.0,
                    "label": "BOUNDARY-WATCH",
                    "row": row_watch_boundary,
                },
            ],
            "evts": [
                # Recent pulse event at -5m (inside 1200s live pulse window -> future at -360m)
                {"t": now - 5 * 60, "mhz": 2462.0, "kind": "deauth", "layer": "wifi"},
                # Historical event at -365m (5m before -360m -> within 1200s replay pulse window)
                {"t": now - 365 * 60, "mhz": 5500.0, "kind": "deauth", "layer": "wifi"},
                # Older historical event at -400m (40m before -360m -> outside 1200s replay pulse window)
                {"t": now - 400 * 60, "mhz": 5785.0, "kind": "deauth", "layer": "wifi"},
            ],
            "watch": ["w:active:watch", "w:future:watch", "w:past:watch", "c:boundary:watch"],
        }

        page, errors = self._open_field_page(field_data)
        try:
            res = page.evaluate(
                """() => {
                    stopFieldLoop();
                    var origRaf = window.requestAnimationFrame;
                    var origCaf = window.cancelAnimationFrame;
                    window.requestAnimationFrame = function() { return 1; };
                    window.cancelAnimationFrame = function() {};

                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var origArc = ctx.arc;
                    var origFillRect = ctx.fillRect;
                    var origFillText = ctx.fillText;
                    var origDrawImage = ctx.drawImage;
                    var arcs = [];
                    var fills = [];
                    var texts = [];
                    var draws = [];
                    ctx.arc = function(x, y, r) {
                        arcs.push({x: x, y: y, r: r, strokeStyle: this.strokeStyle});
                        return origArc.apply(this, arguments);
                    };
                    ctx.fillRect = function(x, y, w, h) {
                        fills.push({x: x, y: y, w: w, h: h, fillStyle: this.fillStyle});
                        return origFillRect.apply(this, arguments);
                    };
                    ctx.fillText = function(txt, x, y) {
                        texts.push({txt: txt, x: x, y: y});
                        return origFillText.apply(this, arguments);
                    };
                    ctx.drawImage = function() {
                        draws.push(arguments.length);
                        return origDrawImage.apply(this, arguments);
                    };

                    function maxChannelInStrip(y0, h) {
                        var data = ctx.getImageData(0, y0, FW, h).data;
                        var maxR = 0, maxG = 0, maxB = 0;
                        for (var i = 0; i < data.length; i += 4) {
                            if (data[i] > maxR) maxR = data[i];
                            if (data[i + 1] > maxG) maxG = data[i + 1];
                            if (data[i + 2] > maxB) maxB = data[i + 2];
                        }
                        return {maxR: maxR, maxG: maxG, maxB: maxB};
                    }

                    function maxChannelAround(cx, cy, rad, yMax) {
                        var x0 = Math.max(0, Math.floor(cx - rad));
                        var y0 = Math.max(0, Math.floor(cy - rad));
                        var x1 = Math.min(FW, Math.ceil(cx + rad));
                        var y1 = Math.min(yMax, Math.ceil(cy + rad));
                        if (x1 <= x0 || y1 <= y0) return {maxR: 0, maxG: 0, maxB: 0};
                        var data = ctx.getImageData(x0, y0, x1 - x0, y1 - y0).data;
                        var maxR = 0, maxG = 0, maxB = 0;
                        for (var i = 0; i < data.length; i += 4) {
                            if (data[i] > maxR) maxR = data[i];
                            if (data[i + 1] > maxG) maxG = data[i + 1];
                            if (data[i + 2] > maxB) maxB = data[i + 2];
                        }
                        return {maxR: maxR, maxG: maxG, maxB: maxB};
                    }

                    var out = {};
                    try {
                        FL.wifi = 1; FL.lte = 1; FL.evt = 1; FL.watch = 1;
                        buildField();

                        // 1. Scrub Time Machine to -360m (active branch)
                        TM.on = true;
                        TM.t = F.t1 - 360 * 60;
                        var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                        var dimLimit = Math.max(0, Math.floor(ty - 2));
                        out.ty = ty;

                        arcs = []; fills = []; texts = [];
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1000);

                        // Animated pulse/watch rings have r != 9 (static evt markers have r === 9)
                        var tmAnimArcs = arcs.filter(function(a) { return a.r !== 9; });
                        out.tmActiveAnimArcYs = tmAnimArcs.map(function(a) { return a.y; });
                        out.tmActiveScanlineFills = fills.filter(function(f) {
                            return f.y === 0 && f.h === 2 && f.fillStyle.indexOf('45, 204, 211') >= 0;
                        }).length;
                        out.tmActiveDimFills = fills.filter(function(f) {
                            return f.y === 0 && f.fillStyle.indexOf('0.72') >= 0;
                        }).length;
                        out.tmActiveTopStrip = maxChannelInStrip(0, 2);

                        var peLiveFuture = F_PULSE_EVTS[0];
                        var epHistPulse = F_EVT_PTS.filter(function(e) { return Math.abs(e.mhz - 5500) < 1; })[0];
                        var epHistOld = F_EVT_PTS.filter(function(e) { return Math.abs(e.mhz - 5785) < 1; })[0];
                        var activeAcrossWatch = F_WATCH_PTS.filter(function(w) { return w.label === 'ACTIVE-WATCH'; })[0];
                        var futureOnlyWatch = F_WATCH_PTS.filter(function(w) { return w.label === 'FUTURE-ONLY-WATCH'; })[0];
                        var pastWatch = F_WATCH_PTS.filter(function(w) { return w.label === 'PAST-WATCH'; })[0];
                        var boundaryWatch = F_WATCH_PTS.filter(function(w) { return w.label === 'BOUNDARY-WATCH'; })[0];

                        // Verify prevMi lookup exists and is Int16Array
                        out.prevMiIsInt16 = !!(activeAcrossWatch && activeAcrossWatch.prevMi instanceof Int16Array);

                        // Active-across-cursor emitter renders its watch ring anchored at ty
                        var activeWatchArcs = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - activeAcrossWatch.x) < 1;
                        });
                        out.activeAcrossArcYs = activeWatchArcs.map(function(a) { return a.y; });

                        // Re-anchored watched emitter redraws its label below ty
                        var activeTexts = texts.filter(function(t) { return t.txt === 'ACTIVE-WATCH'; });
                        out.activeLabelYs = activeTexts.map(function(t) { return t.y; });
                        out.futureOnlyLabelCount = texts.filter(function(t) { return t.txt === 'FUTURE-ONLY-WATCH'; }).length;

                        // Strictly future-only emitter renders no watch ring
                        out.futureOnlyArcCount = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - futureOnlyWatch.x) < 1;
                        }).length;

                        // Past and boundary watched emitters render their rings
                        out.pastWatchArcCount = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - pastWatch.x) < 1 && Math.abs(a.y - pastWatch.y) < 1;
                        }).length;
                        out.boundaryWatchArcCount = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - boundaryWatch.x) < 1 && Math.abs(a.y - boundaryWatch.y) < 1;
                        }).length;

                        // Historical event within 1200s of TM.t pulses; future (-5m) and older (-400m) do not
                        out.histPulseArcCount = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - epHistPulse.x) < 1 && Math.abs(a.y - epHistPulse.y) < 1;
                        }).length;
                        out.futurePulseArcCount = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - peLiveFuture.x) < 1 && Math.abs(a.y - peLiveFuture.y) < 1;
                        }).length;
                        out.oldHistPulseArcCount = tmAnimArcs.filter(function(a) {
                            return Math.abs(a.x - epHistOld.x) < 1 && Math.abs(a.y - epHistOld.y) < 1;
                        }).length;

                        // Check future pulse event region and future-only watch region inside y < ty - 2
                        out.tmActiveFuturePulsePx = maxChannelAround(peLiveFuture.x, peLiveFuture.y, 45, dimLimit);
                        out.tmActiveFutureWatchPx = maxChannelAround(futureOnlyWatch.x, futureOnlyWatch.y, 15, dimLimit);
                        // Boundary watch arc extending above ty - 2 must be dimmed (not full-brightness cyan)
                        out.tmActiveBoundaryAbovePx = boundaryWatch
                            ? maxChannelAround(boundaryWatch.x, Math.max(0, ty - 6), 12, dimLimit)
                            : null;

                        // 1b. Historical event pulsing alone (FL.watch = 0) drives active full redraws (hasPulse = true)
                        FL.evt = 1; FL.watch = 0;
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1500); // initial dirty frame
                        draws = []; arcs = [];
                        fieldLoop(1600); // 100ms later (>= 83ms pulse cadence) -> must full-redraw, not 2px strip
                        out.histOnlyFullDraws = draws.filter(function(argc) { return argc === 3; }).length;
                        out.histOnlyPulseArcs = arcs.filter(function(a) {
                            return a.r !== 9 && Math.abs(a.x - epHistPulse.x) < 1 && Math.abs(a.y - epHistPulse.y) < 1;
                        }).length;

                        // 1c. Edge cases: TM.t < F.t0 (tmMi < 0), TM.t >= F.t1 (clamped), and ty near FH (wy >= ty floor)
                        FL.evt = 0; FL.watch = 1;
                        TM.t = F.t0 - 120;
                        arcs = []; F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1700);
                        out.beforeStartWatchArcs = arcs.length;

                        TM.t = F.t1 + 120;
                        arcs = []; F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1800);
                        out.afterEndWatchArcs = arcs.length;

                        TM.t = F.t0 + 60; // near -24H where ty is within 10px of FH
                        var tyBottom = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                        arcs = []; F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1900);
                        out.bottomEdgeTy = tyBottom;
                        out.bottomEdgeArcYs = arcs.map(function(a) { return a.y; });

                        // 2. Idle branch at -360m (FL.evt = 0, FL.watch = 0)
                        TM.t = F.t1 - 360 * 60;
                        FL.evt = 0; FL.watch = 0;
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(2000); // initial dirty full redraw
                        fills = [];
                        fieldLoop(2200); // idle 2px strip repaint
                        out.tmIdleScanlineFills = fills.filter(function(f) {
                            return f.y === 0 && f.h === 2 && f.fillStyle.indexOf('45, 204, 211') >= 0;
                        }).length;
                        out.tmIdleDimFills = fills.filter(function(f) {
                            return f.y === 0 && f.h === 2 && f.fillStyle.indexOf('0.72') >= 0;
                        }).length;
                        out.tmIdleTopStrip = maxChannelInStrip(0, 2);

                        // 3. Idle branch near NOW (0 <= ty < 2): cyan cursor preserved, no NOW scanline
                        TM.t = F.t1 - 60;
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(3000);
                        fills = [];
                        fieldLoop(3200);
                        out.tmNearIdleCursorFills = fills.filter(function(f) {
                            return f.fillStyle.indexOf('0.9') >= 0 && f.y >= 0 && f.y < 2 && f.h > 0 && f.y + f.h <= 2.01;
                        }).length;
                        out.tmNearIdleScanlineFills = fills.filter(function(f) {
                            return f.y === 0 && f.h === 2 && f.fillStyle.indexOf('45, 204, 211') >= 0 && f.fillStyle.indexOf('0.9') < 0;
                        }).length;

                        // 4. Return to live mode (TM.on = false): pulse rings, watch halos, and NOW scanline resume
                        FL.evt = 1; FL.watch = 1;
                        TM.on = false;
                        TM.t = F.t1;
                        arcs = []; fills = [];
                        fieldLoop(3210); // immediate redraw via stateChanged
                        var liveAnimArcs = arcs.filter(function(a) { return a.r !== 9; });
                        out.liveAnimArcCount = liveAnimArcs.length;
                        out.liveHasFuturePulseArc = liveAnimArcs.some(function(a) {
                            return Math.abs(a.x - peLiveFuture.x) < 1 && Math.abs(a.y - peLiveFuture.y) < 1;
                        });
                        out.liveHasFutureWatchArc = liveAnimArcs.some(function(a) {
                            return Math.abs(a.x - futureOnlyWatch.x) < 1 && Math.abs(a.y - futureOnlyWatch.y) < 1;
                        });
                        out.liveScanlineFills = fills.filter(function(f) {
                            return f.y === 0 && f.h === 2 && f.fillStyle.indexOf('45, 204, 211') >= 0;
                        }).length;
                        out.liveTopStrip = maxChannelInStrip(0, 2);
                    } finally {
                        ctx.arc = origArc;
                        ctx.fillRect = origFillRect;
                        ctx.fillText = origFillText;
                        ctx.drawImage = origDrawImage;
                        window.requestAnimationFrame = origRaf;
                        window.cancelAnimationFrame = origCaf;
                        TM.on = false;
                        FL.wifi = 1; FL.lte = 1; FL.evt = 1; FL.watch = 1;
                    }
                    return out;
                }"""
            )

            # Active branch at -360m: no future rings stroked (all animated arcs have y >= ty)
            self.assertTrue(res["prevMiIsInt16"], "F_WATCH_PTS entries must precompute Int16Array prevMi")
            self.assertGreater(len(res["tmActiveAnimArcYs"]), 0)
            for ay in res["tmActiveAnimArcYs"]:
                self.assertGreaterEqual(
                    ay,
                    res["ty"],
                    f"Future ring leaked at y={ay} above ty={res['ty']}",
                )
            # Active-across-cursor emitter renders its watch ring anchored at ty and redraws label below ty
            self.assertEqual(len(res["activeAcrossArcYs"]), 1)
            self.assertAlmostEqual(res["activeAcrossArcYs"][0], res["ty"], delta=1.5)
            self.assertEqual(len(res["activeLabelYs"]), 1)
            self.assertGreater(res["activeLabelYs"][0], res["ty"])
            # Strictly future-only emitter renders no ring and no redrawn label
            self.assertEqual(res["futureOnlyArcCount"], 0)
            self.assertEqual(res["futureOnlyLabelCount"], 0)
            # Past and boundary emitters render their rings
            self.assertEqual(res["pastWatchArcCount"], 1)
            self.assertEqual(res["boundaryWatchArcCount"], 1)
            # Historical event within 1200s of TM.t pulses; future (-5m) and older (-400m) do not
            self.assertEqual(res["histPulseArcCount"], 1)
            self.assertEqual(res["futurePulseArcCount"], 0)
            self.assertEqual(res["oldHistPulseArcCount"], 0)
            # Historical event pulsing alone drives active full redraws
            self.assertEqual(res["histOnlyFullDraws"], 1)
            self.assertEqual(res["histOnlyPulseArcs"], 1)
            # Edge cases: before window start -> 0 rings; after window end -> all 4 clamped; bottom edge -> wy >= ty
            self.assertEqual(res["beforeStartWatchArcs"], 0)
            self.assertEqual(res["afterEndWatchArcs"], 4)
            self.assertGreater(len(res["bottomEdgeArcYs"]), 0)
            for ay in res["bottomEdgeArcYs"]:
                self.assertGreaterEqual(
                    ay,
                    res["bottomEdgeTy"],
                    f"Bottom-edge clamped ring leaked at y={ay} above ty={res['bottomEdgeTy']}",
                )

            self.assertEqual(res["tmActiveDimFills"], 1)
            self.assertEqual(res["tmActiveScanlineFills"], 0)
            # Top 2px strip must stay dimmed (no bright cyan NOW scanline: G/B well below 80)
            self.assertLess(res["tmActiveTopStrip"]["maxG"], 60, f"Active top strip leaked: {res['tmActiveTopStrip']}")
            self.assertLess(res["tmActiveTopStrip"]["maxB"], 70, f"Active top strip leaked: {res['tmActiveTopStrip']}")
            # Future pulse & future-only watch areas in y < ty - 2 must stay dimmed (no un-dimmed magenta/cyan)
            self.assertLess(res["tmActiveFuturePulsePx"]["maxR"], 80, f"Future pulse leaked: {res['tmActiveFuturePulsePx']}")
            self.assertLess(res["tmActiveFutureWatchPx"]["maxG"], 80, f"Future watch leaked: {res['tmActiveFutureWatchPx']}")
            if res["tmActiveBoundaryAbovePx"] is not None:
                self.assertLess(
                    res["tmActiveBoundaryAbovePx"]["maxG"],
                    80,
                    f"Boundary ring arc above ty not dimmed: {res['tmActiveBoundaryAbovePx']}",
                )

            # Idle branch at -360m: dim preserved, NOW scanline skipped
            self.assertEqual(res["tmIdleDimFills"], 1)
            self.assertEqual(res["tmIdleScanlineFills"], 0)
            self.assertLess(res["tmIdleTopStrip"]["maxG"], 60, f"Idle top strip leaked: {res['tmIdleTopStrip']}")
            self.assertLess(res["tmIdleTopStrip"]["maxB"], 70, f"Idle top strip leaked: {res['tmIdleTopStrip']}")

            # Idle branch near NOW (0 <= ty < 2): cyan cursor preserved, NOW scanline skipped
            self.assertEqual(res["tmNearIdleCursorFills"], 1)
            self.assertEqual(res["tmNearIdleScanlineFills"], 0)

            # Live mode resumed: all 1 live pulse + 4 watch rings and NOW scanline restored
            self.assertEqual(res["liveAnimArcCount"], 5)
            self.assertTrue(res["liveHasFuturePulseArc"])
            self.assertTrue(res["liveHasFutureWatchArc"])
            self.assertEqual(res["liveScanlineFills"], 1)
            self.assertGreater(res["liveTopStrip"]["maxG"], 45, f"Live NOW scanline missing: {res['liveTopStrip']}")
            self.assertGreater(res["liveTopStrip"]["maxB"], 55, f"Live NOW scanline missing: {res['liveTopStrip']}")

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_time_machine_cutoff_gates_clicks_and_uses_replay_relative_toast_ages(self):
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        prov_payload = _make_mock_field_prov()
        now = int(time.time())
        mins = 1440
        # Time Machine cursor at -360m => tmMaxMi = 1080
        tm_offset_min = 360

        def _row_range(start_mi, end_mi, ch="W"):
            buf = [" "] * mins
            for idx in range(start_mi, end_mi + 1):
                buf[idx] = ch
            return "".join(buf)

        field_payload = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": [
                {
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "kind": "wifi",
                    "mhz": 2412.0,
                    "label": "FUTURE-ONLY-AP",
                    "row": _row_range(1082, 1095),
                },
                {
                    "k": "w:aa:bb:cc:dd:ee:02",
                    "kind": "wifi",
                    "mhz": 5180.0,
                    "label": "PAST-AP",
                    "row": _row_range(0, 5)[:-440] + _row_range(1000, 1040)[1000:],
                },
                {
                    "k": "w:aa:bb:cc:dd:ee:03",
                    "kind": "wifi",
                    "mhz": 5785.0,
                    "label": "LIVE-EDGE-AP",
                    "row": _row_range(1435, 1439),
                },
            ],
            "evts": [
                # Future event 3 min after TM.t (within 14px above ty)
                {
                    "t": now - (tm_offset_min - 3) * 60,
                    "mhz": 2462.0,
                    "rule": "EVIL_TWIN",
                    "k": "w:aa:bb:cc:dd:ee:11",
                    "detail": "FutureEvil",
                    "layer": "wifi",
                },
                # Historical event 60 min before TM.t (420 min before F.t1)
                {
                    "t": now - (tm_offset_min + 60) * 60,
                    "mhz": 5500.0,
                    "rule": "EVIL_TWIN",
                    "k": "w:aa:bb:cc:dd:ee:22",
                    "detail": "PastEvil",
                    "layer": "wifi",
                },
                # Historical legacy LTE event without k, 45 min before TM.t (405 min before F.t1)
                {
                    "t": now - (tm_offset_min + 45) * 60,
                    "mhz": 746.0,
                    "rule": "CELL_RECONFIG",
                    "detail": "PCI 42 n50",
                    "layer": "lte",
                },
            ],
            "watch": [],
        }

        contact_requests = []

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            elif "/api/contact" in url:
                contact_requests.append(url)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "key": "w:test",
                            "kind": "wifi",
                            "meta": {
                                "bssid": "aa:bb:cc:dd:ee:02",
                                "ssid": "TestNet",
                                "freq": 5180,
                                "rssi": -58,
                                "cipher": "WPA2",
                                "vendor": "TestVendor",
                                "first_seen": now - 36000,
                                "last_seen": now - 3600,
                            },
                            "note": "",
                            "watch": False,
                            "active_days_7d": 1,
                        }
                    ),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            page.evaluate("setView('field');")
            page.wait_for_function(
                "typeof F !== 'undefined' && F !== null && FIMG !== null && F_EVT_PTS.length === 3"
            )
            page.wait_for_timeout(150)

            def _reset_ui():
                contact_requests.clear()
                page.evaluate(
                    """() => {
                        var d = document.getElementById('drawer');
                        if (d) d.style.display = 'none';
                        var t = document.getElementById('toast');
                        if (t) t.textContent = '';
                    }"""
                )

            def _click_canvas(cx, cy):
                pos = page.evaluate(
                    """(p) => {
                        var r = document.getElementById('field').getBoundingClientRect();
                        return {x: r.left + p.x * (r.width / FW), y: r.top + p.y * (r.height / FH)};
                    }""",
                    {"x": cx, "y": cy},
                )
                page.mouse.click(pos["x"], pos["y"])
                page.wait_for_timeout(80)

            def _ui_state():
                return page.evaluate(
                    """() => ({
                        drawer: document.getElementById('drawer').style.display,
                        toast: document.getElementById('toast').textContent
                    })"""
                )

            # Activate Time Machine at -360m
            geom = page.evaluate(
                """() => {
                    TM.on = true;
                    TM.t = F.t1 - 360 * 60;
                    F_DIRTY = true;
                    var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                    var byDetail = {};
                    for (var i = 0; i < F_EVT_PTS.length; i++) {
                        byDetail[F_EVT_PTS[i].detail] = {x: F_EVT_PTS[i].x, y: F_EVT_PTS[i].y};
                    }
                    return {
                        ty: ty,
                        evts: byDetail,
                        futureAp: {x: fX(2412), y: fY(1088), yBoundary: fY(1082)},
                        pastAp: {x: fX(5180), y: fY(1020)},
                        liveAp: {x: fX(5785), y: fY(1438)},
                        emptyHist: {x: fX(1200), y: fY(1020)}
                    };
                }"""
            )
            ty = geom["ty"]
            fut_evt = geom["evts"]["FutureEvil"]
            past_evt = geom["evts"]["PastEvil"]
            past_lte = geom["evts"]["PCI 42 n50"]

            # Sanity check: FutureEvil and FUTURE-ONLY-AP are within 14px above ty
            self.assertLess(fut_evt["y"], ty)
            self.assertLess(ty - fut_evt["y"], 10)
            self.assertLess(geom["futureAp"]["yBoundary"], ty)
            self.assertLess(ty - geom["futureAp"]["yBoundary"], 8)

            # 1. Click above ty on future event -> blocked completely (no drawer, no toast)
            _reset_ui()
            _click_canvas(fut_evt["x"], fut_evt["y"])
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(st["toast"], "")
            self.assertEqual(contact_requests, [])

            # 2. Click above ty on future emitter -> blocked completely (no drawer, no toast)
            _reset_ui()
            _click_canvas(geom["futureAp"]["x"], geom["futureAp"]["y"])
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(st["toast"], "")
            self.assertEqual(contact_requests, [])

            # 3. Boundary click within 14px below ty near future event -> does not leak future event
            _reset_ui()
            _click_canvas(fut_evt["x"], ty + 3)
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(contact_requests, [])
            self.assertIn("NO EMITTER @", st["toast"])
            self.assertNotIn("FutureEvil", st["toast"])
            self.assertNotIn("359 MIN AGO", st["toast"])

            # 4. Boundary click within 12px below ty near future-only emitter -> does not leak future emitter
            _reset_ui()
            _click_canvas(geom["futureAp"]["x"], ty + 3)
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(contact_requests, [])
            self.assertIn("NO EMITTER @", st["toast"])
            self.assertNotIn("359 MIN AGO", st["toast"])

            # 5. Miss click in historical region (mi~1020, ~60 min before TM.t) -> replay-relative toast age
            _reset_ui()
            _click_canvas(geom["emptyHist"]["x"], geom["emptyHist"]["y"])
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertIn("NO EMITTER @", st["toast"])
            m_tm_miss = re.search(r"/ (\d+) MIN AGO", st["toast"])
            self.assertIsNotNone(m_tm_miss, f"Expected MIN AGO in toast: {st['toast']}")
            tm_miss_age = int(m_tm_miss.group(1))
            self.assertGreaterEqual(tm_miss_age, 58)
            self.assertLessEqual(tm_miss_age, 62)

            # 6. Historical event with k below ty -> opens drawer and shows replay-relative age (60 MIN AGO)
            _reset_ui()
            _click_canvas(past_evt["x"], past_evt["y"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            st = _ui_state()
            self.assertTrue(any("w%3Aaa%3Abb%3Acc%3Add%3Aee%3A22" in u for u in contact_requests))
            self.assertIn("EVIL_TWIN @ 5500 MHZ / 60 MIN AGO - PastEvil", st["toast"])

            # 7. Historical event without k below ty -> no drawer, replay-relative age (45 MIN AGO)
            _reset_ui()
            _click_canvas(past_lte["x"], past_lte["y"])
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(contact_requests, [])
            self.assertIn("CELL_RECONFIG @ 746 MHZ / 45 MIN AGO - PCI 42 n50", st["toast"])

            # 8. Historical emitter below ty -> opens drawer
            _reset_ui()
            _click_canvas(geom["pastAp"]["x"], geom["pastAp"]["y"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            self.assertTrue(any("w%3Aaa%3Abb%3Acc%3Add%3Aee%3A02" in u for u in contact_requests))

            # 9. Edge case: TM.t predates 24h window (tmMaxMi < 0) -> blocks all hits safely
            _reset_ui()
            page.evaluate("TM.on = true; TM.t = F.t1 - 1500 * 60;")
            _click_canvas(geom["pastAp"]["x"], geom["pastAp"]["y"])
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(st["toast"], "")
            self.assertEqual(contact_requests, [])

            # Also exercise py >= ty with tmMaxMi < 0 so rLen=0 clamp blocks bucket-0 emitter
            _reset_ui()
            page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var r = c.getBoundingClientRect();
                    var cx = r.left + fX(5180) * (r.width / FW);
                    var cy = r.top + (FH - 0.05) * (r.height / FH);
                    c.onclick.call(c, {clientX: cx, clientY: cy});
                }"""
            )
            page.wait_for_timeout(80)
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            self.assertEqual(contact_requests, [])
            self.assertIn("NO EMITTER @", st["toast"])
            self.assertIn("/ 0 MIN AGO", st["toast"])

            # 10. Edge case: TM.t >= F.t1 (stale F) -> current buckets stay clickable
            _reset_ui()
            page.evaluate("TM.on = true; TM.t = F.t1 + 30;")
            _click_canvas(geom["liveAp"]["x"], geom["liveAp"]["y"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            self.assertTrue(any("w%3Aaa%3Abb%3Acc%3Add%3Aee%3A03" in u for u in contact_requests))

            # 11. Edge case: non-finite TM.t -> falls back safely to F.t1 without throwing
            _reset_ui()
            page.evaluate("TM.on = true; TM.t = NaN;")
            _click_canvas(past_evt["x"], past_evt["y"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            st = _ui_state()
            self.assertIn("EVIL_TWIN @ 5500 MHZ / 420 MIN AGO - PastEvil", st["toast"])

            # 12. Live mode (TM.on = false) -> future-relative events/emitters clickable, live-relative ages
            _reset_ui()
            page.evaluate("TM.on = false; TM.t = F.t1;")
            _click_canvas(fut_evt["x"], fut_evt["y"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            st = _ui_state()
            self.assertTrue(any("w%3Aaa%3Abb%3Acc%3Add%3Aee%3A11" in u for u in contact_requests))
            self.assertIn("EVIL_TWIN @ 2462 MHZ / 357 MIN AGO - FutureEvil", st["toast"])

            _reset_ui()
            _click_canvas(geom["futureAp"]["x"], geom["futureAp"]["y"])
            page.wait_for_function("document.getElementById('drawer').style.display === 'block'")
            self.assertTrue(any("w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01" in u for u in contact_requests))

            _reset_ui()
            _click_canvas(geom["emptyHist"]["x"], geom["emptyHist"]["y"])
            st = _ui_state()
            self.assertEqual(st["drawer"], "none")
            m_live_miss = re.search(r"/ (\d+) MIN AGO", st["toast"])
            self.assertIsNotNone(m_live_miss, f"Expected MIN AGO in toast: {st['toast']}")
            live_miss_age = int(m_live_miss.group(1))
            self.assertEqual(live_miss_age - tm_miss_age, 359)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_tm_paused_and_idle_stop_raf_freeze_rings_filter_future_markers_and_wake_on_play_resize(self):
        now = int(time.time())
        mins = 1440
        # Past watched emitter active up to -500m (below ty at both -6m and -360m)
        row_watch_past = " " * 700 + "Y" * 240 + " " * 500
        # Regular emitter on 5180 MHz
        row_wifi_5180 = " " * 500 + "W" * 940
        field_data = {
            "t0": now - mins * 60,
            "t1": now,
            "mins": mins,
            "keys": [
                {
                    "k": "w:watch:past",
                    "kind": "wifi",
                    "mhz": 2437.0,
                    "label": "WATCH-PAST",
                    "row": row_watch_past,
                },
                {
                    "k": "w:steady:5g",
                    "kind": "wifi",
                    "mhz": 5180.0,
                    "label": "STEADY-5G",
                    "row": row_wifi_5180,
                },
            ],
            "evts": [
                # Past pulse event at -10m (inside 20m pulse window, <= TM.t at -6m)
                {
                    "t": now - 10 * 60,
                    "mhz": 2412.0,
                    "rule": "EVIL_TWIN",
                    "k": "w:aa:bb:cc:dd:ee:01",
                    "detail": "PastPulseEvil",
                    "layer": "wifi",
                },
                # Future pulse event at -2m (inside 20m pulse window, > TM.t at -6m)
                {
                    "t": now - 2 * 60,
                    "mhz": 2462.0,
                    "rule": "EVIL_TWIN",
                    "k": "w:aa:bb:cc:dd:ee:02",
                    "detail": "FuturePulseEvil",
                    "layer": "wifi",
                },
                # Future static-only event at -120m (outside 20m pulse window, > TM.t at -360m)
                # Placed at 1400 MHz where there is no emitter streak so any bleed is unmistakable.
                {
                    "t": now - 120 * 60,
                    "mhz": 1400.0,
                    "rule": "EVIL_TWIN",
                    "k": "w:aa:bb:cc:dd:ee:03",
                    "detail": "FutureStaticEvil",
                    "layer": "wifi",
                },
                # Past static-only event at -420m (below ty at -360m)
                {
                    "t": now - 420 * 60,
                    "mhz": 1600.0,
                    "rule": "EVIL_TWIN",
                    "k": "w:aa:bb:cc:dd:ee:04",
                    "detail": "PastStaticEvil",
                    "layer": "wifi",
                },
            ],
            "watch": ["w:watch:past"],
        }

        page, errors = self._open_field_page(field_data)
        try:
            # 1. Verify zero rAF rescheduling in paused TM (hasPulse=true) and idle replay (hasPulse=false)
            page.evaluate(
                """() => {
                    stopFieldLoop();
                    window._origRaf = window.requestAnimationFrame.bind(window);
                    window._origCaf = window.cancelAnimationFrame.bind(window);
                    window._rafCounts = { scheduled: 0, runs: 0, fullBlits: 0, stripBlits: 0 };
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    window._origDraw = ctx.drawImage.bind(ctx);
                    ctx.drawImage = function() {
                        if (arguments.length === 3) window._rafCounts.fullBlits++;
                        else if (arguments.length === 9) window._rafCounts.stripBlits++;
                        return window._origDraw.apply(null, arguments);
                    };
                    window.requestAnimationFrame = function(cb) {
                        if (cb === fieldLoop) window._rafCounts.scheduled++;
                        return window._origRaf(function(ts) {
                            if (cb === fieldLoop) window._rafCounts.runs++;
                            cb(ts);
                        });
                    };
                    window.cancelAnimationFrame = function(id) {
                        return window._origCaf(id);
                    };
                    // Enter paused Time Machine at -6m with hasPulse=true
                    tmSet(6);
                }"""
            )
            page.wait_for_timeout(120)
            page.evaluate("window._rafCounts = { scheduled: 0, runs: 0, fullBlits: 0, stripBlits: 0 };")
            page.wait_for_timeout(320)
            paused_stats = page.evaluate(
                "({ counts: window._rafCounts, fraf: FRAF, tmOn: TM.on, tmPlay: TM.play })"
            )
            self.assertTrue(paused_stats["tmOn"])
            self.assertFalse(paused_stats["tmPlay"])
            self.assertEqual(paused_stats["fraf"], 0)
            self.assertEqual(paused_stats["counts"]["scheduled"], 0)
            self.assertEqual(paused_stats["counts"]["runs"], 0)
            self.assertEqual(paused_stats["counts"]["fullBlits"], 0)
            self.assertEqual(paused_stats["counts"]["stripBlits"], 0)

            # 2. Idle Time Machine playback (TM.on=true, TM.play=true, hasPulse=false) must not self-reschedule
            page.evaluate(
                """() => {
                    FL.evt = 0; FL.watch = 0;
                    TM.play = true;
                    startFieldLoop();
                }"""
            )
            page.wait_for_timeout(120)
            page.evaluate("window._rafCounts = { scheduled: 0, runs: 0, fullBlits: 0, stripBlits: 0 };")
            page.wait_for_timeout(320)
            idle_play_stats = page.evaluate(
                "({ counts: window._rafCounts, fraf: FRAF })"
            )
            self.assertEqual(idle_play_stats["fraf"], 0)
            self.assertEqual(idle_play_stats["counts"]["scheduled"], 0)
            self.assertEqual(idle_play_stats["counts"]["runs"], 0)
            self.assertEqual(idle_play_stats["counts"]["stripBlits"], 0)

            # Restore layers & pause for next checks
            page.evaluate("FL.evt = 1; FL.watch = 1; TM.play = false; tmSet(6);")
            page.wait_for_timeout(100)

            # 3. Click #tmpb to play -> wakes fieldLoop and reschedules rAF while hasPulse=true;
            #    click #tmpb again to pause -> repaints frozen frame and stops rAF
            page.evaluate("window._rafCounts = { scheduled: 0, runs: 0, fullBlits: 0, stripBlits: 0 };")
            page.evaluate("document.getElementById('tmpb').click();")
            page.wait_for_timeout(220)
            playing_stats = page.evaluate(
                "({ counts: window._rafCounts, fraf: FRAF, tmPlay: TM.play })"
            )
            self.assertTrue(playing_stats["tmPlay"])
            self.assertNotEqual(playing_stats["fraf"], 0)
            self.assertGreaterEqual(playing_stats["counts"]["runs"], 2)

            page.evaluate("document.getElementById('tmpb').click();")
            page.wait_for_timeout(120)
            page.evaluate("window._rafCounts = { scheduled: 0, runs: 0, fullBlits: 0, stripBlits: 0 };")
            page.wait_for_timeout(300)
            after_pause_stats = page.evaluate(
                "({ counts: window._rafCounts, fraf: FRAF, tmPlay: TM.play })"
            )
            self.assertFalse(after_pause_stats["tmPlay"])
            self.assertEqual(after_pause_stats["fraf"], 0)
            self.assertEqual(after_pause_stats["counts"]["scheduled"], 0)
            self.assertEqual(after_pause_stats["counts"]["runs"], 0)

            # 4. Frozen ring radii across wall-clock advances when paused + finite fallback for TM.t = 0 / NaN
            ring_check = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var origArc = ctx.arc;
                    var origDateNow = Date.now;
                    var arcs = [];
                    ctx.arc = function(x, y, r) {
                        arcs.push({x: x, y: y, r: r, strokeStyle: this.strokeStyle});
                        return origArc.apply(this, arguments);
                    };
                    var fakeNow = (F.t1 + 10) * 1000;
                    Date.now = function() { return fakeNow; };
                    try {
                        TM.on = true; TM.play = false; TM.t = F.t1 - 6 * 60;
                        F_DIRTY = true;
                        arcs = [];
                        fieldLoop();
                        var pass1 = arcs.slice();

                        fakeNow += 1700;
                        F_DIRTY = true;
                        arcs = [];
                        fieldLoop();
                        var pass2 = arcs.slice();

                        // Edge case: TM.t = 0 and TM.t = NaN fall back cleanly without NaN radii
                        TM.t = 0; F_DIRTY = true; arcs = [];
                        fieldLoop();
                        var zeroAllFinite = arcs.every(function(a) { return isFinite(a.r); });

                        TM.t = NaN; F_DIRTY = true; arcs = [];
                        fieldLoop();
                        var nanAllFinite = arcs.every(function(a) { return isFinite(a.r); });

                        return {
                            pass1: pass1,
                            pass2: pass2,
                            zeroAllFinite: zeroAllFinite,
                            nanAllFinite: nanAllFinite
                        };
                    } finally {
                        ctx.arc = origArc;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertGreater(len(ring_check["pass1"]), 0)
            self.assertEqual(ring_check["pass1"], ring_check["pass2"])
            self.assertTrue(ring_check["zeroAllFinite"])
            self.assertTrue(ring_check["nanAllFinite"])

            # 5. Future static F_EVT_PTS markers above TM.t are filtered (no bleed through veil);
            #    past static markers stay visible; live mode restores future markers
            marker_check = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    function maxR(cx, cy, rad) {
                        var x0 = Math.max(0, Math.floor(cx - rad));
                        var y0 = Math.max(0, Math.floor(cy - rad));
                        var x1 = Math.min(FW, Math.ceil(cx + rad));
                        var y1 = Math.min(FH, Math.ceil(cy + rad));
                        var data = ctx.getImageData(x0, y0, x1 - x0, y1 - y0).data;
                        var m = 0;
                        for (var i = 0; i < data.length; i += 4) {
                            if (data[i] > m) m = data[i];
                        }
                        return m;
                    }
                    var futPt = F_EVT_PTS.filter(function(p) { return p.detail === 'FutureStaticEvil'; })[0];
                    var pastPt = F_EVT_PTS.filter(function(p) { return p.detail === 'PastStaticEvil'; })[0];

                    tmSet(360);
                    fieldLoop();
                    var pausedFutureMaxR = maxR(futPt.x, futPt.y, 14);
                    var pausedPastMaxR = maxR(pastPt.x, pastPt.y, 14);

                    tmLive();
                    fieldLoop();
                    var liveFutureMaxR = maxR(futPt.x, futPt.y, 14);

                    return {
                        pausedFutureMaxR: pausedFutureMaxR,
                        pausedPastMaxR: pausedPastMaxR,
                        liveFutureMaxR: liveFutureMaxR
                    };
                }"""
            )
            self.assertLess(
                marker_check["pausedFutureMaxR"],
                25,
                f"Future static EVIL_TWIN marker bled through veil: {marker_check}",
            )
            self.assertGreater(
                marker_check["pausedPastMaxR"],
                180,
                f"Past static EVIL_TWIN marker missing: {marker_check}",
            )
            self.assertGreater(
                marker_check["liveFutureMaxR"],
                180,
                f"Future static EVIL_TWIN marker not restored in live mode: {marker_check}",
            )

            # 6. Resize while paused wakes fieldLoop once so TM cursor & overlays repaint over raw FIMG blit
            page.evaluate("tmSet(360);")
            page.wait_for_timeout(120)
            self.assertEqual(page.evaluate("FRAF"), 0)
            page.set_viewport_size({"width": 1440, "height": 900})
            page.evaluate("syncFieldSize();")
            page.wait_for_timeout(150)
            resize_check = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var ty = Math.round(fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60))));
                    var row = ctx.getImageData(0, Math.max(0, ty), FW, 2).data;
                    var maxG = 0, maxB = 0;
                    for (var i = 0; i < row.length; i += 4) {
                        if (row[i + 1] > maxG) maxG = row[i + 1];
                        if (row[i + 2] > maxB) maxB = row[i + 2];
                    }
                    return { fraf: FRAF, fw: FW, fh: FH, maxG: maxG, maxB: maxB };
                }"""
            )
            self.assertEqual(resize_check["fraf"], 0)
            # Cyan Time Machine cursor line (rgba(45,204,211,0.9)) must be painted after resize
            self.assertGreater(resize_check["maxG"], 150, f"TM cursor lost after resize: {resize_check}")
            self.assertGreater(resize_check["maxB"], 150, f"TM cursor lost after resize: {resize_check}")

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_load_field_etag_304_caching_auth_merge_and_edge_cases(self):
        field_payload = _make_mock_field()
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        req_log = []
        resp_plan = [
            # 1. Initial 200 with ETag
            {"status": 200, "etag": '"field-v1"', "body": json.dumps(field_payload)},
            # 2. Unchanged poll -> 304 Not Modified with same ETag
            {"status": 304, "etag": '"field-v1"', "body": ""},
            # 3. Transient 503 error -> keeps FETAG and F
            {"status": 503, "etag": None, "body": json.dumps({"error": "field database temporarily unavailable"})},
            # 4. Recovery via 304 with rotated ETag -> clears error banner, skips buildField
            {"status": 304, "etag": '"field-v1b"', "body": ""},
            # 5. Updated snapshot 200 with new ETag -> rebuilds field
            {"status": 200, "etag": '"field-v2"', "body": json.dumps(field_payload)},
            # 6. 200 without ETag -> clears FETAG to null
            {"status": 200, "etag": None, "body": json.dumps(field_payload)},
            # 7. Unexpected 304 when F is null -> clears FETAG, sets error, schedules retry
            {"status": 304, "etag": '"stale-etag"', "body": ""},
            # 8. Recovery 200 after unexpected 304 -> omits If-None-Match
            {"status": 200, "etag": '"field-v3"', "body": json.dumps(field_payload)},
        ]

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                headers = dict(route.request.headers)
                req_log.append(
                    {
                        "if_none_match": headers.get("if-none-match"),
                        "authorization": headers.get("authorization"),
                    }
                )
                step = resp_plan.pop(0) if resp_plan else {
                    "status": 200,
                    "etag": '"field-fallback"',
                    "body": json.dumps(field_payload),
                }
                resp_headers = {"Cache-Control": "no-cache"}
                if step["etag"] is not None:
                    resp_headers["ETag"] = step["etag"]
                route.fulfill(
                    status=step["status"],
                    content_type="application/json",
                    headers=resp_headers,
                    body=step["body"],
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                """() => {
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    try { sessionStorage.setItem('deck_token', 'test-bearer-tok'); } catch (e) {}
                    window._buildCount = 0;
                    var origBuild = buildField;
                    buildField = function() {
                        window._buildCount++;
                        return origBuild.apply(this, arguments);
                    };
                    window._jsonCalls = 0;
                    var origJson = Response.prototype.json;
                    Response.prototype.json = function() {
                        window._jsonCalls++;
                        return origJson.apply(this, arguments);
                    };
                }"""
            )

            # Step 1: Initial 200 stores ETag and runs buildField()
            page.evaluate("setView('field');")
            page.wait_for_function(
                "typeof F !== 'undefined' && F !== null && !FLOAD_INFLIGHT && FNEXT > 0"
            )
            page.wait_for_timeout(150)
            s1 = page.evaluate(
                "({fetag: FETAG, buildCount: window._buildCount, jsonCalls: window._jsonCalls, fstat: document.getElementById('fstat').textContent, fnext: FNEXT, fretryN: FRETRY_N})"
            )
            self.assertEqual(s1["fetag"], '"field-v1"')
            self.assertGreaterEqual(s1["buildCount"], 1)
            self.assertIn("EMITTERS", s1["fstat"])
            self.assertEqual(s1["fretryN"], 0)
            self.assertIsNone(req_log[0]["if_none_match"])
            self.assertEqual(req_log[0]["authorization"], "Bearer test-bearer-tok")
            b1 = s1["buildCount"]
            j1 = s1["jsonCalls"]

            # Step 2: Subsequent poll sends If-None-Match merged with Authorization;
            # 304 skips buildField() and r.json(), refreshes FNEXT, keeps F & #fstat intact
            page.evaluate("FNEXT = 0; loadField();")
            page.wait_for_function("!FLOAD_INFLIGHT && FNEXT > 0")
            s2 = page.evaluate(
                "({fetag: FETAG, buildCount: window._buildCount, jsonCalls: window._jsonCalls, fstat: document.getElementById('fstat').textContent, fretryN: FRETRY_N, fretryT: FRETRY_T})"
            )
            self.assertEqual(len(req_log), 2)
            self.assertEqual(req_log[1]["if_none_match"], '"field-v1"')
            self.assertEqual(req_log[1]["authorization"], "Bearer test-bearer-tok")
            self.assertEqual(s2["fetag"], '"field-v1"')
            self.assertEqual(s2["buildCount"], b1, "304 cache hit must not call buildField()")
            self.assertEqual(s2["jsonCalls"], j1, "304 cache hit must not call r.json()")
            self.assertIn("EMITTERS", s2["fstat"])
            self.assertEqual(s2["fretryN"], 0)
            self.assertEqual(s2["fretryT"], 0)

            # Step 3: Transient 503 preserves FETAG & F while setting error banner
            page.evaluate("FNEXT = 0; loadField();")
            page.wait_for_function(
                "!FLOAD_INFLIGHT && document.getElementById('fstat').textContent.indexOf('FIELD ERR:') === 0"
            )
            s3 = page.evaluate(
                "({fetag: FETAG, hasF: F !== null, buildCount: window._buildCount, jsonCalls: window._jsonCalls, fnext: FNEXT, fretryN: FRETRY_N, fstat: document.getElementById('fstat').textContent})"
            )
            self.assertEqual(s3["fetag"], '"field-v1"')
            self.assertTrue(s3["hasF"])
            self.assertEqual(s3["buildCount"], b1)
            self.assertEqual(s3["fnext"], 0)
            self.assertGreater(s3["fretryN"], 0)
            self.assertIn("FIELD ERR:", s3["fstat"])
            j3 = s3["jsonCalls"]

            # Step 4: Later 304 recovers cleanly, updates rotated ETag, clears error banner, skips buildField & r.json
            page.evaluate("loadField();")
            page.wait_for_function("!FLOAD_INFLIGHT && FNEXT > 0")
            s4 = page.evaluate(
                "({fetag: FETAG, buildCount: window._buildCount, jsonCalls: window._jsonCalls, fstat: document.getElementById('fstat').textContent, fretryN: FRETRY_N, fretryT: FRETRY_T})"
            )
            self.assertEqual(req_log[3]["if_none_match"], '"field-v1"')
            self.assertEqual(s4["fetag"], '"field-v1b"')
            self.assertEqual(s4["buildCount"], b1, "304 recovery must not call buildField()")
            self.assertEqual(s4["jsonCalls"], j3, "304 recovery must not call r.json()")
            self.assertIn("EMITTERS", s4["fstat"])
            self.assertNotIn("FIELD ERR:", s4["fstat"])
            self.assertEqual(s4["fretryN"], 0)
            self.assertEqual(s4["fretryT"], 0)

            # Step 5: Updated 200 with new ETag stores new ETag and runs buildField()
            page.evaluate("FNEXT = 0; loadField();")
            page.wait_for_function("!FLOAD_INFLIGHT && FNEXT > 0")
            s5 = page.evaluate("({fetag: FETAG, buildCount: window._buildCount})")
            self.assertEqual(req_log[4]["if_none_match"], '"field-v1b"')
            self.assertEqual(s5["fetag"], '"field-v2"')
            self.assertEqual(s5["buildCount"], b1 + 1)

            # Step 6: 200 without ETag clears FETAG to null
            page.evaluate("FNEXT = 0; loadField();")
            page.wait_for_function("!FLOAD_INFLIGHT && FNEXT > 0")
            s6 = page.evaluate("({fetag: FETAG, buildCount: window._buildCount})")
            self.assertEqual(req_log[5]["if_none_match"], '"field-v2"')
            self.assertIsNone(s6["fetag"])
            self.assertEqual(s6["buildCount"], b1 + 2)

            # Step 7: Unexpected 304 when F is null clears FETAG, resets FNEXT, sets error, schedules retry
            page.evaluate("F = null; FETAG = '\"stale-etag\"'; FNEXT = 0; loadField();")
            page.wait_for_function(
                "!FLOAD_INFLIGHT && document.getElementById('fstat').textContent === 'FIELD ERR: HTTP 304'"
            )
            s7 = page.evaluate(
                "({fetag: FETAG, fnext: FNEXT, fretryT: FRETRY_T, fretryN: FRETRY_N, buildCount: window._buildCount})"
            )
            self.assertIsNone(req_log[6]["if_none_match"], "Must not send If-None-Match when F is null")
            self.assertIsNone(s7["fetag"])
            self.assertEqual(s7["fnext"], 0)
            self.assertNotEqual(s7["fretryT"], 0)
            self.assertGreater(s7["fretryN"], 0)
            self.assertEqual(s7["buildCount"], b1 + 2)

            # Step 8: Subsequent poll fetches full 200 without If-None-Match and recovers
            page.evaluate("loadField();")
            page.wait_for_function("!FLOAD_INFLIGHT && F !== null && FNEXT > 0")
            s8 = page.evaluate(
                "({fetag: FETAG, buildCount: window._buildCount, fretryN: FRETRY_N, fstat: document.getElementById('fstat').textContent})"
            )
            self.assertIsNone(req_log[7]["if_none_match"])
            self.assertEqual(s8["fetag"], '"field-v3"')
            self.assertEqual(s8["buildCount"], b1 + 3)
            self.assertEqual(s8["fretryN"], 0)
            self.assertIn("EMITTERS", s8["fstat"])

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_field_watch_source_unification_and_cursor_cache_invalidation(self):
        field_payload = _make_mock_field()
        prov_payload = _make_mock_field_prov()
        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        meta_state = {"body": {}, "etag": None}
        action_log = []

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            elif "/api/meta" in url:
                headers = {"Cache-Control": "no-cache"}
                if meta_state["etag"]:
                    headers["ETag"] = meta_state["etag"]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    headers=headers,
                    body=json.dumps(meta_state["body"]),
                )
            elif "/api/contact" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "key": "w:aa:bb:cc:dd:ee:01",
                            "watch": "w:aa:bb:cc:dd:ee:01" in (meta_state["body"].get("watch") or []),
                            "note": "",
                            "facts": {"ssid": "HOME-2G", "bssid": "aa:bb:cc:dd:ee:01"},
                            "hist": [],
                        }
                    ),
                )
            elif "/api/action" in url:
                payload = json.loads(route.request.post_data or "{}")
                action_log.append(payload)
                cur = list(meta_state["body"].get("watch") or [])
                if payload.get("action") == "watch_add":
                    if payload.get("key") not in cur:
                        cur.append(payload.get("key"))
                elif payload.get("action") == "watch_del":
                    cur = [k for k in cur if k != payload.get("key")]
                meta_state["body"] = {"watch": cur, "occ": {}, "presence_1h": 0}
                meta_state["etag"] = f'"meta-act-{len(action_log)}"'
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True}),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.evaluate(
                """() => {
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                }"""
            )
            page.evaluate("setView('field');")
            page.wait_for_function("typeof F !== 'undefined' && F !== null && FIMG !== null")
            page.wait_for_timeout(120)

            # 1. Pre-sync fallback: /api/meta returned {}, so F.watch (['c:202']) is used
            s1 = page.evaluate(
                """() => ({
                    synced: WATCH_SYNCED,
                    watchPts: F_WATCH_PTS.map(function(p){ return p.label; }),
                    c202: fieldIsWatched(F.keys[1]),
                    w01: fieldIsWatched(F.keys[3])
                })"""
            )
            self.assertFalse(s1["synced"])
            self.assertEqual(s1["watchPts"], ["PCI 202 B3"])
            self.assertTrue(s1["c202"])
            self.assertFalse(s1["w01"])

            # 2. Live watch addition via /api/meta updates F_WATCH_PTS, fieldIsWatched, and F_KB_TGT.watched
            meta_state["body"] = {
                "watch": ["c:202", "w:AA:BB:CC:DD:EE:01"],
                "occ": {},
                "presence_1h": 0,
            }
            meta_state["etag"] = '"meta-v2"'
            page.evaluate("fm();")
            page.wait_for_function("WATCH_SYNCED === true && F_WATCH_PTS.length === 2")
            page.evaluate(
                """() => {
                    F_KB_SEL = { mode: 'emitter', id: 'w:aa:bb:cc:dd:ee:01' };
                    startFieldLoop();
                }"""
            )
            page.wait_for_function("F_KB_TGT && F_KB_TGT.id === 'w:aa:bb:cc:dd:ee:01'")
            s2 = page.evaluate(
                """() => ({
                    synced: WATCH_SYNCED,
                    watchPts: F_WATCH_PTS.map(function(p){ return p.label; }),
                    w01: fieldIsWatched(F.keys[3]),
                    kbWatched: F_KB_TGT ? F_KB_TGT.watched : null
                })"""
            )
            self.assertTrue(s2["synced"])
            self.assertEqual(set(s2["watchPts"]), {"PCI 202 B3", "HOME-2G"})
            self.assertTrue(s2["w01"])
            self.assertTrue(s2["kbWatched"])

            # 3. Direct live WATCH deletion clears F_KB_TGT.watched on the next animation frame
            page.evaluate("delete WATCH['w:AA:BB:CC:DD:EE:01'];")
            page.wait_for_function(
                "F_KB_TGT && F_KB_TGT.id === 'w:aa:bb:cc:dd:ee:01' && F_KB_TGT.watched === false"
            )
            s3 = page.evaluate(
                """() => ({
                    w01: fieldIsWatched(F.keys[3]),
                    kbWatched: F_KB_TGT ? F_KB_TGT.watched : null
                })"""
            )
            self.assertFalse(s3["w01"])
            self.assertFalse(s3["kbWatched"])

            # 4. Unwatching cached F.watch emitter via /api/meta (watch: []) clears ring and badge
            page.evaluate(
                """() => {
                    F_KB_SEL = { mode: 'emitter', id: 'c:202' };
                    startFieldLoop();
                }"""
            )
            page.wait_for_function("F_KB_TGT && F_KB_TGT.id === 'c:202' && F_KB_TGT.watched === true")
            meta_state["body"] = {"watch": [], "occ": {}, "presence_1h": 0}
            meta_state["etag"] = '"meta-v3"'
            page.evaluate("fm();")
            page.wait_for_function(
                "F_WATCH_PTS.length === 0 && F_KB_TGT && F_KB_TGT.id === 'c:202' && F_KB_TGT.watched === false"
            )
            s4 = page.evaluate(
                """() => ({
                    synced: WATCH_SYNCED,
                    staleFWatch: F.watch.slice(),
                    watchPtsLen: F_WATCH_PTS.length,
                    c202: fieldIsWatched(F.keys[1]),
                    kbWatched: F_KB_TGT ? F_KB_TGT.watched : null
                })"""
            )
            self.assertTrue(s4["synced"])
            self.assertEqual(s4["staleFWatch"], ["c:202"])
            self.assertEqual(s4["watchPtsLen"], 0)
            self.assertFalse(s4["c202"])
            self.assertFalse(s4["kbWatched"])

            # 5. Drawer dwS.onclick immediately updates WATCH, F_WATCH_PTS, and F_KB_TGT.watched
            page.evaluate(
                """() => {
                    F_KB_SEL = { mode: 'emitter', id: 'w:aa:bb:cc:dd:ee:01' };
                    openDrawer('w:aa:bb:cc:dd:ee:01');
                }"""
            )
            page.wait_for_function("DW && DW.key === 'w:aa:bb:cc:dd:ee:01'")
            page.click("#dwS")
            page.wait_for_function(
                "F_WATCH_PTS.length === 1 && F_KB_TGT && F_KB_TGT.id === 'w:aa:bb:cc:dd:ee:01' && F_KB_TGT.watched === true"
            )
            page.click("#dwS")
            page.wait_for_function(
                "F_WATCH_PTS.length === 0 && F_KB_TGT && F_KB_TGT.id === 'w:aa:bb:cc:dd:ee:01' && F_KB_TGT.watched === false"
            )
            self.assertEqual(len(action_log), 2)
            self.assertEqual(action_log[0]["action"], "watch_add")
            self.assertEqual(action_log[1]["action"], "watch_del")

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_replay_watch_labels_collision_placement_backing_pills_and_width_cache(self):
        field_payload = _make_mock_field()
        # Add 6 co-channel watched emitters at 5180 MHz active across the full 24h window
        # (so their live y is near NOW, above the replay scanline ty at -360m).
        full_row = "W" * field_payload["mins"]
        co_watch_keys = []
        for idx in range(6):
            k = f"w:cc:dd:ee:00:00:0{idx + 1}"
            field_payload["keys"].append(
                {
                    "k": k,
                    "kind": "wifi",
                    "mhz": 5180.0,
                    "label": f"REPLAY-W5G-{idx + 1}",
                    "row": full_row,
                }
            )
            co_watch_keys.append(k)
        field_payload["watch"] = co_watch_keys
        prov_payload = _make_mock_field_prov()

        page = self.browser.new_page(viewport={"width": 1920, "height": 1200})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        def _route_api(route):
            url = route.request.url
            if "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(prov_payload),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_payload),
                )
            elif "/api/meta" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"watch": co_watch_keys, "occ": {}, "presence_1h": 0}),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", _route_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
            )
            page.wait_for_function("typeof setView === 'function'")
            page.evaluate("setView('field');")
            page.wait_for_function("F && FIMG && F_WATCH_PTS.length === 6")

            res = page.evaluate(
                """() => {
                    var c = $('field');
                    var ctx = c.getContext('2d');
                    var origArc = ctx.arc;
                    var origFillRect = ctx.fillRect;
                    var origStrokeRect = ctx.strokeRect;
                    var origFillText = ctx.fillText;
                    var origMeasureText = ctx.measureText;
                    var origRaf = window.requestAnimationFrame;
                    var origCaf = window.cancelAnimationFrame;

                    var ops = [];
                    var measureCalls = 0;
                    ctx.arc = function(x, y, r, sa, ea) {
                        ops.push({op: 'arc', x: x, y: y, r: r});
                        return origArc.apply(this, arguments);
                    };
                    ctx.fillRect = function(x, y, w, h) {
                        ops.push({op: 'fillRect', x: x, y: y, w: w, h: h, fillStyle: String(this.fillStyle)});
                        return origFillRect.apply(this, arguments);
                    };
                    ctx.strokeRect = function(x, y, w, h) {
                        ops.push({op: 'strokeRect', x: x, y: y, w: w, h: h, strokeStyle: String(this.strokeStyle)});
                        return origStrokeRect.apply(this, arguments);
                    };
                    ctx.fillText = function(txt, x, y) {
                        var tw = origMeasureText.call(this, String(txt)).width;
                        ops.push({
                            op: 'fillText',
                            text: String(txt),
                            x: x,
                            y: y,
                            w: tw,
                            fillStyle: String(this.fillStyle),
                            textAlign: this.textAlign,
                            textBaseline: this.textBaseline
                        });
                        return origFillText.apply(this, arguments);
                    };
                    ctx.measureText = function(txt) {
                        measureCalls++;
                        return origMeasureText.apply(this, arguments);
                    };
                    window.requestAnimationFrame = function() { return 0; };
                    window.cancelAnimationFrame = function() {};

                    var out = {};
                    try {
                        stopFieldLoop();
                        FL.evt = 0;
                        FL.watch = 1;
                        TM.on = true;
                        TM.play = false;
                        TM.t = F.t1 - 360 * 60;
                        var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                        out.ty = ty;
                        out.fw = FW;
                        out.fh = FH;

                        // Set non-default align/baseline to verify restore
                        ctx.textAlign = 'right';
                        ctx.textBaseline = 'top';

                        // Frame 1: measureText populates wp.tw cache
                        ops = [];
                        measureCalls = 0;
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1000);
                        out.frame1Ops = ops.slice();
                        out.frame1MeasureCalls = measureCalls;
                        out.afterAlign = ctx.textAlign;
                        out.afterBaseline = ctx.textBaseline;
                        out.cachedWidths = F_WATCH_PTS.map(function(w) { return w.tw; });

                        // Frame 2: cached wp.tw avoids measureText calls
                        ops = [];
                        measureCalls = 0;
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1200);
                        out.frame2MeasureCalls = measureCalls;
                        out.frame2TextCount = ops.filter(function(o) { return o.op === 'fillText'; }).length;

                        // Dense co-channel test in short canvas (FH=140) for opposite-side flip + skip
                        var origF = F, origFW = FW, origFH = FH;
                        var denseKeys = [], denseWatch = [];
                        var dRow = new Array(1441).join('W');
                        for (var di = 0; di < 16; di++) {
                            var dk = 'w:dense:rp:' + di;
                            denseKeys.push({k: dk, kind: 'wifi', mhz: 5180.0, label: 'DENSE-RP-' + di, row: dRow});
                            denseWatch.push(dk);
                        }
                        F = {t0: origF.t0, t1: origF.t1, mins: 1440, keys: denseKeys, evts: [], watch: denseWatch};
                        FW = 1178; FH = 140;
                        var origWatch = WATCH;
                        WATCH = {};
                        for (var wi = 0; wi < denseWatch.length; wi++) WATCH[denseWatch[wi]] = 1;
                        buildField();
                        var denseTy = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                        ops = [];
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1400);
                        out.denseTy = denseTy;
                        out.denseFx = fX(5180);
                        out.denseArcs = ops.filter(function(o) { return o.op === 'arc'; }).length;
                        out.denseTexts = ops.filter(function(o) { return o.op === 'fillText'; });

                        // Near-bottom scanline (minY > maxY): skip all replay labels cleanly, keep rings
                        TM.t = F.t0 + 60;
                        var bottomTy = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                        ops = [];
                        F_DIRTY = true; F_LAST_TS = 0;
                        fieldLoop(1600);
                        out.bottomTy = bottomTy;
                        out.bottomArcs = ops.filter(function(o) { return o.op === 'arc'; }).length;
                        out.bottomTexts = ops.filter(function(o) { return o.op === 'fillText'; }).length;
                        out.bottomPillRects = ops.filter(function(o) {
                            return o.op === 'fillRect' && o.fillStyle.indexOf('8, 14, 28') >= 0;
                        }).length;

                        // Restore state
                        WATCH = origWatch;
                        F = origF; FW = origFW; FH = origFH;
                        buildField();
                    } finally {
                        ctx.arc = origArc;
                        ctx.fillRect = origFillRect;
                        ctx.strokeRect = origStrokeRect;
                        ctx.fillText = origFillText;
                        ctx.measureText = origMeasureText;
                        window.requestAnimationFrame = origRaf;
                        window.cancelAnimationFrame = origCaf;
                        ctx.textAlign = 'start';
                        ctx.textBaseline = 'alphabetic';
                        TM.on = false;
                        FL.evt = 1; FL.watch = 1;
                    }
                    return out;
                }"""
            )

            ops = res["frame1Ops"]
            ty = res["ty"]
            fw = res["fw"]
            fh = res["fh"]

            # 1. All 6 pulsing watch rings are drawn before any replay label fillText
            arc_indices = [i for i, o in enumerate(ops) if o["op"] == "arc"]
            text_indices = [i for i, o in enumerate(ops) if o["op"] == "fillText"]
            self.assertEqual(len(arc_indices), 6)
            self.assertEqual(len(text_indices), 6)
            self.assertLess(max(arc_indices), min(text_indices))

            # 2. Canvas textAlign and textBaseline are restored after the label pass
            self.assertEqual(res["afterAlign"], "right")
            self.assertEqual(res["afterBaseline"], "top")

            # 3. Every replay label has a dark backing fillRect + magenta strokeRect immediately before fillText,
            #    stays below ty, inside [4, FW - 66], and has non-overlapping pill boxes
            pill_boxes = []
            for ti in text_indices:
                txt_op = ops[ti]
                stroke_op = ops[ti - 1]
                fill_op = ops[ti - 2]
                self.assertEqual(fill_op["op"], "fillRect", f"Missing backing fillRect before {txt_op['text']}")
                self.assertIn("8, 14, 28", fill_op["fillStyle"])
                self.assertEqual(stroke_op["op"], "strokeRect", f"Missing border strokeRect before {txt_op['text']}")
                self.assertIn("200, 52, 134", stroke_op["strokeStyle"])

                # Pill contains text and stays within bounds
                self.assertGreater(fill_op["y"], ty, f"Pill crossed above ty: {fill_op} vs ty={ty}")
                self.assertLessEqual(fill_op["y"] + fill_op["h"], fh)
                self.assertGreaterEqual(fill_op["x"], 4)
                self.assertLessEqual(fill_op["x"] + fill_op["w"], fw - 66 + 0.01)
                self.assertGreater(txt_op["y"], ty)
                self.assertGreaterEqual(txt_op["x"], fill_op["x"])
                self.assertLessEqual(txt_op["x"] + txt_op["w"], fill_op["x"] + fill_op["w"] + 0.01)

                pill_boxes.append(
                    (
                        txt_op["text"],
                        fill_op["x"],
                        fill_op["y"],
                        fill_op["x"] + fill_op["w"],
                        fill_op["y"] + fill_op["h"],
                    )
                )

            for i_a in range(len(pill_boxes)):
                na, ax0, ay0, ax1, ay1 = pill_boxes[i_a]
                for i_b in range(i_a + 1, len(pill_boxes)):
                    nb, bx0, by0, bx1, by1 = pill_boxes[i_b]
                    overlaps = ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0
                    self.assertFalse(
                        overlaps,
                        f"Replay watch label pills overlap: {na} {(ax0, ay0, ax1, ay1)} vs {nb} {(bx0, by0, bx1, by1)}",
                    )

            # 4. Cached text widths avoid repeated measureText calls on subsequent frames
            self.assertEqual(res["frame1MeasureCalls"], 6)
            self.assertTrue(all(w > 0 for w in res["cachedWidths"]))
            self.assertEqual(res["frame2MeasureCalls"], 0)
            self.assertEqual(res["frame2TextCount"], 6)

            # 5. Dense co-channel emitters flip sides, skip unplaceable labels, and keep all watch rings
            dense_texts = res["denseTexts"]
            self.assertEqual(res["denseArcs"], 16)
            self.assertGreater(len(dense_texts), 0)
            self.assertLess(len(dense_texts), 16, "Expected unplaceable dense replay labels to be skipped")
            has_right = any(t["x"] > res["denseFx"] for t in dense_texts)
            has_left = any(t["x"] + t["w"] < res["denseFx"] for t in dense_texts)
            self.assertTrue(has_right and has_left, "Expected dense replay labels on both sides of 5180 MHz")
            for i_a in range(len(dense_texts)):
                a = dense_texts[i_a]
                ax0, ay0, ax1, ay1 = a["x"] - 4, a["y"] - 12, a["x"] + a["w"] + 4, a["y"] + 4
                for i_b in range(i_a + 1, len(dense_texts)):
                    b = dense_texts[i_b]
                    bx0, by0, bx1, by1 = b["x"] - 4, b["y"] - 12, b["x"] + b["w"] + 4, b["y"] + 4
                    self.assertFalse(
                        ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0,
                        f"Dense replay labels overlap: {a} vs {b}",
                    )

            # 6. Scanline near bottom skips replay labels cleanly while preserving watch rings
            self.assertEqual(res["bottomArcs"], 16)
            self.assertEqual(res["bottomTexts"], 0)
            self.assertEqual(res["bottomPillRects"], 0)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()

    def test_pointer_hover_reticle_badge_cursor_touch_guard_and_keyboard_handoff(self):
        field_data = _make_mock_field()
        # Add a watched emitter and an event overlapping an emitter so we test WATCH badge & event priority.
        field_data["watch"] = ["w:aa:bb:cc:dd:ee:01"]
        evt_t = field_data["t1"] - 120 * 60
        field_data["evts"] = [
            {
                "t": evt_t,
                "mhz": 2437.0,
                "rule": "EVIL_TWIN",
                "k": "w:aa:bb:cc:dd:ee:01",
                "detail": "spoofed AP",
                "layer": "wifi",
            }
        ]
        page, errors = self._open_field_page(
            field_data, viewport={"width": 1280, "height": 800}
        )
        try:
            # 1. Verify emitter hover: cursor:pointer, reticle crosshair + dual rings, WATCH badge, silent ARIA
            res = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var ctx = c.getContext('2d');
                    var r = c.getBoundingClientRect();
                    var origArc = ctx.arc;
                    var origFillText = ctx.fillText;
                    var origSetDash = ctx.setLineDash;
                    var origAnnounce = window.announceCanvasStatus;
                    var origOpenDrawer = window.openDrawer;
                    var origToast = window.toast;
                    var ops = [];
                    var announcements = [];
                    var opened = [];
                    var toasts = [];
                    ctx.arc = function(x, y, rad, s, e) {
                        ops.push({op: 'arc', x: x, y: y, r: rad, strokeStyle: ctx.strokeStyle});
                        return origArc.apply(this, arguments);
                    };
                    ctx.fillText = function(txt, x, y) {
                        ops.push({op: 'fillText', text: String(txt), x: x, y: y, fillStyle: ctx.fillStyle});
                        return origFillText.apply(this, arguments);
                    };
                    ctx.setLineDash = function(seg) {
                        ops.push({op: 'setLineDash', seg: Array.prototype.slice.call(seg || [])});
                        return origSetDash.apply(this, arguments);
                    };
                    window.announceCanvasStatus = function(msg) { announcements.push(String(msg)); };
                    window.openDrawer = function(k, opts) { opened.push({k: k, opts: opts || null}); };
                    window.toast = function(msg) { toasts.push(String(msg)); };

                    function fireMove(px, py) {
                        ops = [];
                        var ev = new MouseEvent('mousemove', {
                            bubbles: true,
                            clientX: r.left + px * (r.width / FW),
                            clientY: r.top + py * (r.height / FH)
                        });
                        c.dispatchEvent(ev);
                    }
                    function fireClick(px, py) {
                        var ev = new MouseEvent('click', {
                            bubbles: true,
                            clientX: r.left + px * (r.width / FW),
                            clientY: r.top + py * (r.height / FH)
                        });
                        c.dispatchEvent(ev);
                    }

                    var out = {};
                    try {
                        stopFieldLoop();
                        // Pick a point on the 2437 MHz Wi-Fi emitter ribbon away from the 120m event
                        var emX = fX(2437.0);
                        var emY = fY(F.mins - 1 - 300);
                        fireMove(emX, emY);
                        out.emitterHover = {
                            tgtMode: F_HOVER_TGT ? F_HOVER_TGT.mode : null,
                            tgtId: F_HOVER_TGT ? F_HOVER_TGT.id : null,
                            cursor: c.style.cursor,
                            computedCursor: getComputedStyle(c).cursor,
                            hasDash: ops.some(function(o) { return o.op === 'setLineDash' && o.seg.length === 2; }),
                            rings: ops.filter(function(o) { return o.op === 'arc' && (o.r === 14 || o.r === 8); }).map(function(o) { return o.r; }),
                            texts: ops.filter(function(o) { return o.op === 'fillText'; }).map(function(o) { return o.text; }),
                            announcements: announcements.length
                        };

                        // Click at the exact hovered emitter point -> opens drawer, no miss toast
                        opened = []; toasts = [];
                        fireClick(emX, emY);
                        out.emitterClick = { opened: opened.slice(), toasts: toasts.slice() };

                        // 2. Hover over the event marker overlapping the 2437 MHz ribbon -> prioritizes event
                        var ep = F_EVT_PTS[0];
                        fireMove(ep.x, ep.y);
                        out.eventHover = {
                            tgtMode: F_HOVER_TGT ? F_HOVER_TGT.mode : null,
                            tgtRule: F_HOVER_TGT ? F_HOVER_TGT.rule : null,
                            cursor: c.style.cursor,
                            texts: ops.filter(function(o) { return o.op === 'fillText'; }).map(function(o) { return o.text; }),
                            announcements: announcements.length
                        };
                        opened = []; toasts = [];
                        fireClick(ep.x, ep.y);
                        out.eventClick = {
                            openedKey: opened.length ? opened[0].k : null,
                            hasEvtOpt: !!(opened.length && opened[0].opts && opened[0].opts.evt),
                            toastCount: toasts.length,
                            firstToast: toasts[0] || ''
                        };

                        // 3. Move to empty canvas space -> clears hover reticle and restores crosshair cursor
                        var emptyX = fX(3500.0);
                        var emptyY = fY(F.mins - 1 - 10);
                        fireMove(emptyX, emptyY);
                        out.emptyMiss = {
                            tgt: F_HOVER_TGT,
                            cursor: c.style.cursor,
                            computedCursor: getComputedStyle(c).cursor,
                            rings: ops.filter(function(o) { return o.op === 'arc' && (o.r === 14 || o.r === 8); }).length
                        };

                        // 4. Keyboard selection + pointer hover + mouseleave returns to F_KB_TGT without clearing F_KB_SEL
                        c.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
                        var kbId = F_KB_SEL ? F_KB_SEL.id : null;
                        fireMove(emX, emY);
                        var hoverOverKb = {
                            hoverId: F_HOVER_TGT ? F_HOVER_TGT.id : null,
                            kbStillSet: !!(F_KB_SEL && F_KB_SEL.id === kbId)
                        };
                        ops = [];
                        c.dispatchEvent(new MouseEvent('mouseleave', { bubbles: false }));
                        out.kbReturn = {
                            kbId: kbId,
                            hoverOverKb: hoverOverKb,
                            hoverAfterLeave: F_HOVER_TGT,
                            kbAfterLeave: F_KB_SEL ? F_KB_SEL.id : null,
                            cursorAfterLeave: c.style.cursor,
                            ringsAfterLeave: ops.filter(function(o) { return o.op === 'arc' && (o.r === 14 || o.r === 8); }).length
                        };

                        // 5. Arrow key and Escape clear F_HOVER_TGT
                        fireMove(emX, emY);
                        c.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
                        var hoverAfterArrow = F_HOVER_TGT;
                        fireMove(emX, emY);
                        c.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
                        out.kbClear = {
                            hoverAfterArrow: hoverAfterArrow,
                            hoverAfterEsc: F_HOVER_TGT,
                            kbAfterEsc: F_KB_SEL,
                            cursorAfterEsc: c.style.cursor
                        };

                        // 6. Layer toggle clears F_HOVER_TGT
                        fireMove(emX, emY);
                        var hadHoverBeforeToggle = !!F_HOVER_TGT;
                        document.querySelector('#fbar .tb[data-l="evt"]').click();
                        out.toggleClear = {
                            hadHoverBeforeToggle: hadHoverBeforeToggle,
                            hoverAfterToggle: F_HOVER_TGT,
                            cursorAfterToggle: c.style.cursor
                        };
                        // Restore evt layer
                        document.querySelector('#fbar .tb[data-l="evt"]').click();

                        // 7. Touch guard: touchend suppresses synthetic mousemove within 500ms
                        c.dispatchEvent(new Event('touchstart', { bubbles: true }));
                        c.dispatchEvent(new Event('touchend', { bubbles: true }));
                        fireMove(emX, emY);
                        out.touchGuard = {
                            hoverAfterTouchMove: F_HOVER_TGT,
                            cursorAfterTouchMove: c.style.cursor
                        };
                    } finally {
                        ctx.arc = origArc;
                        ctx.fillText = origFillText;
                        ctx.setLineDash = origSetDash;
                        window.announceCanvasStatus = origAnnounce;
                        window.openDrawer = origOpenDrawer;
                        window.toast = origToast;
                    }
                    return out;
                }"""
            )

            # Assert emitter hover
            eh = res["emitterHover"]
            self.assertEqual(eh["tgtMode"], "emitter")
            self.assertEqual(eh["tgtId"], "w:aa:bb:cc:dd:ee:01")
            self.assertEqual(eh["cursor"], "pointer")
            self.assertEqual(eh["computedCursor"], "pointer")
            self.assertTrue(eh["hasDash"])
            self.assertIn(14, eh["rings"])
            self.assertIn(8, eh["rings"])
            self.assertTrue(
                any("HOME-2G" in t and "2437 MHz" in t and "WIFI" in t and "WATCH" in t for t in eh["texts"]),
                f"Expected emitter WATCH badge text, got {eh['texts']}",
            )
            self.assertEqual(eh["announcements"], 0, "Pointer hover must not call announceCanvasStatus")

            # Assert emitter click matches preview
            self.assertEqual(len(res["emitterClick"]["opened"]), 1)
            self.assertEqual(res["emitterClick"]["opened"][0]["k"], "w:aa:bb:cc:dd:ee:01")
            self.assertEqual(res["emitterClick"]["toasts"], [])

            # Assert event hover prioritization & badge
            evh = res["eventHover"]
            self.assertEqual(evh["tgtMode"], "event")
            self.assertEqual(evh["tgtRule"], "EVIL_TWIN")
            self.assertEqual(evh["cursor"], "pointer")
            self.assertTrue(
                any("EVT EVIL_TWIN" in t and "2437 MHz" in t and "-120m" in t for t in evh["texts"]),
                f"Expected event badge text, got {evh['texts']}",
            )
            self.assertEqual(evh["announcements"], 0, "Pointer hover on event must not call announceCanvasStatus")
            self.assertEqual(res["eventClick"]["openedKey"], "w:aa:bb:cc:dd:ee:01")
            self.assertTrue(res["eventClick"]["hasEvtOpt"])
            self.assertIn("EVIL_TWIN", res["eventClick"]["firstToast"])

            # Assert empty space miss clears reticle and restores crosshair
            self.assertIsNone(res["emptyMiss"]["tgt"])
            self.assertEqual(res["emptyMiss"]["cursor"], "")
            self.assertEqual(res["emptyMiss"]["computedCursor"], "crosshair")
            self.assertEqual(res["emptyMiss"]["rings"], 0)

            # Assert keyboard handoff & mouseleave restoration
            self.assertIsNotNone(res["kbReturn"]["kbId"])
            self.assertTrue(res["kbReturn"]["hoverOverKb"]["kbStillSet"])
            self.assertIsNone(res["kbReturn"]["hoverAfterLeave"])
            self.assertEqual(res["kbReturn"]["kbAfterLeave"], res["kbReturn"]["kbId"])
            self.assertEqual(res["kbReturn"]["cursorAfterLeave"], "")
            self.assertEqual(res["kbReturn"]["ringsAfterLeave"], 2)

            # Assert arrow and Escape clear F_HOVER_TGT
            self.assertIsNone(res["kbClear"]["hoverAfterArrow"])
            self.assertIsNone(res["kbClear"]["hoverAfterEsc"])
            self.assertIsNone(res["kbClear"]["kbAfterEsc"])
            self.assertEqual(res["kbClear"]["cursorAfterEsc"], "")

            # Assert layer toggle clears F_HOVER_TGT
            self.assertTrue(res["toggleClear"]["hadHoverBeforeToggle"])
            self.assertIsNone(res["toggleClear"]["hoverAfterToggle"])
            self.assertEqual(res["toggleClear"]["cursorAfterToggle"], "")

            # Assert touch guard suppresses synthetic mousemove
            self.assertIsNone(res["touchGuard"]["hoverAfterTouchMove"])
            self.assertEqual(res["touchGuard"]["cursorAfterTouchMove"], "")

            # Wait for the 500ms touch guard window to expire before testing Time Machine hover
            page.wait_for_timeout(550)

            # 8. Time Machine paused replay: future region (py < ty) produces no hit,
            #    historical target redraws on demand without scheduling a continuous rAF chain.
            tm_res = page.evaluate(
                """() => {
                    var c = document.getElementById('field');
                    var r = c.getBoundingClientRect();
                    var origRaf = window.requestAnimationFrame;
                    var rafScheduled = 0;
                    window.requestAnimationFrame = function(cb) {
                        if (cb === fieldLoop) rafScheduled++;
                        return origRaf.apply(this, arguments);
                    };
                    var out = {};
                    try {
                        // Enter paused Time Machine at -360 min (6 hours ago)
                        tmSet(360);
                        stopFieldLoop();
                        fieldLoop();
                        rafScheduled = 0;
                        var ty = fY(Math.max(0, Math.min(F.mins, F.mins - (F.t1 - TM.t) / 60)));
                        var futureY = Math.max(4, ty - 40);
                        var histY = Math.min(FH - 20, ty + 60);
                        var emX = fX(2437.0);

                        // Move into dimmed future region above ty -> no hit, crosshair cursor, no rAF
                        c.dispatchEvent(new MouseEvent('mousemove', {
                            bubbles: true,
                            clientX: r.left + emX * (r.width / FW),
                            clientY: r.top + futureY * (r.height / FH)
                        }));
                        out.futureHit = F_HOVER_TGT;
                        out.futureCursor = getComputedStyle(c).cursor;
                        out.futureRaf = rafScheduled;

                        // Move onto valid historical target below ty -> hit, pointer cursor, still 0 rAF (paused TM)
                        c.dispatchEvent(new MouseEvent('mousemove', {
                            bubbles: true,
                            clientX: r.left + emX * (r.width / FW),
                            clientY: r.top + histY * (r.height / FH)
                        }));
                        out.histHitId = F_HOVER_TGT ? F_HOVER_TGT.id : null;
                        out.histCursor = c.style.cursor;
                        out.histRaf = rafScheduled;
                        out.histFraf = FRAF;
                    } finally {
                        window.requestAnimationFrame = origRaf;
                        tmLive();
                    }
                    return out;
                }"""
            )
            self.assertIsNone(tm_res["futureHit"])
            self.assertEqual(tm_res["futureCursor"], "crosshair")
            self.assertEqual(tm_res["futureRaf"], 0)
            self.assertEqual(tm_res["histHitId"], "w:aa:bb:cc:dd:ee:01")
            self.assertEqual(tm_res["histCursor"], "pointer")
            self.assertEqual(tm_res["histRaf"], 0, "Paused Time Machine hover must not schedule continuous rAF")
            self.assertEqual(tm_res["histFraf"], 0)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
