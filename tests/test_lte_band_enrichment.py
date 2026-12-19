"""Tests for server-side LTE band/frequency enrichment and scope band mapping.

Covers:
1. 3GPP TS 36.101 earfcn_info() and earfcn_mhz() across all 14 bands.
2. Additive LTE enrichment in s2_bundle() and parity with field_bundle().
3. Strict ES5 compatibility and no duplicate global function declarations in deck/index.html.
4. End-to-end Playwright browser verification of HUD scope, boot scope, contacts list,
   and LTE tab (including Band 4, Band 7, Band 41, 2.4 GHz/5 GHz Wi-Fi, legacy fallback,
   and unknown EARFCN handling).
"""

import http.server
import json
import os
import re
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except Exception:
    HAS_PLAYWRIGHT = False


# 3GPP TS 36.101 Table 5.7.3-1: (band, lo, hi, f_dl_low, ul_offset)
ALL_14_BANDS = (
    ("B2", 600, 1199, 1930.0, -80.0),
    ("B3", 1200, 1949, 1805.0, -95.0),
    ("B4", 1950, 2399, 2110.0, -400.0),
    ("B5", 2400, 2649, 869.0, -45.0),
    ("B7", 2750, 3449, 2620.0, -120.0),
    ("B12", 5010, 5179, 729.0, -30.0),
    ("B13", 5180, 5279, 746.0, 31.0),
    ("B17", 5730, 5849, 734.0, -30.0),
    ("B25", 8040, 8689, 1930.0, -80.0),
    ("B26", 8690, 9039, 859.0, -45.0),
    ("B30", 9770, 9869, 2350.0, -45.0),
    ("B41", 39650, 41589, 2496.0, 0.0),
    ("B66", 66436, 67335, 2110.0, -400.0),
    ("B71", 68586, 68935, 617.0, 46.0),
)


def _create_rf_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE watch (key TEXT PRIMARY KEY, label TEXT, ts REAL);
        CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT, ts REAL);
        CREATE TABLE wifi (
            bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT,
            rssi INT, cipher TEXT, oui TEXT, first REAL, last REAL
        );
        CREATE TABLE rssi_hist (key TEXT, ts REAL, v INT);
        CREATE TABLE cells (ts REAL, sim INT, data TEXT);
        CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL);
        CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE phy (ts REAL, rssi REAL);
        CREATE TABLE mib (ts REAL, pci INT, earfcn INT, data TEXT);
        CREATE TABLE sib1 (ts REAL, pci INT, earfcn INT, data TEXT);
        CREATE TABLE ring_manifest (ts REAL, name TEXT, size INT, sha TEXT);
        """
    )
    conn.commit()
    return conn


class TestEarfcnInfoAndServerEnrichment(unittest.TestCase):
    """Server-side 3GPP TS 36.101 earfcn_info(), earfcn_mhz(), and s2_bundle()."""

    def test_earfcn_info_and_mhz_all_14_bands(self):
        self.assertEqual(len(deck_server._LTE_EARFCN_BANDS), 14)
        for band, lo, hi, f_low, ul_off in ALL_14_BANDS:
            mid = (lo + hi) // 2
            for earfcn in (lo, mid, hi):
                expected_dl = round(f_low + 0.1 * (earfcn - lo), 1)
                expected_ul = round(expected_dl + ul_off, 1)
                info = deck_server.earfcn_info(earfcn)
                self.assertIsNotNone(info, f"Expected info for {band} EARFCN {earfcn}")
                self.assertEqual(info["band"], band)
                self.assertEqual(info["dl_mhz"], expected_dl)
                self.assertEqual(info["ul_mhz"], expected_ul)
                self.assertEqual(deck_server.earfcn_mhz(earfcn), expected_dl)

    def test_tdd_b41_and_reverse_duplex_bands(self):
        b41 = deck_server.earfcn_info(40620)
        self.assertEqual(b41, {"band": "B41", "dl_mhz": 2593.0, "ul_mhz": 2593.0})
        b13 = deck_server.earfcn_info(5230)
        self.assertEqual(b13, {"band": "B13", "dl_mhz": 751.0, "ul_mhz": 782.0})
        b71 = deck_server.earfcn_info(68761)
        self.assertEqual(b71, {"band": "B71", "dl_mhz": 634.5, "ul_mhz": 680.5})
        b4 = deck_server.earfcn_info(2110)
        self.assertEqual(b4, {"band": "B4", "dl_mhz": 2126.0, "ul_mhz": 1726.0})
        b7 = deck_server.earfcn_info(3100)
        self.assertEqual(b7, {"band": "B7", "dl_mhz": 2655.0, "ul_mhz": 2535.0})

    def test_invalid_and_unmapped_earfcn_return_none(self):
        for bad in (None, True, False, -1, 0, 599, 2650, 99999, "2110", 2110.5, [], {}):
            self.assertIsNone(deck_server.earfcn_info(bad))
            self.assertIsNone(deck_server.earfcn_mhz(bad))

    def test_s2_bundle_enriches_lte_cells_and_matches_field_bundle(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_enrich_")
        orig_sent = deck_server.SENT
        orig_rfdb = deck_server.RFDB
        orig_ring = deck_server.RING_DIR
        try:
            deck_server.SENT = tmpdir
            db_path = os.path.join(tmpdir, "rf.db")
            deck_server.RFDB = db_path
            deck_server.RING_DIR = os.path.join(tmpdir, "ring")
            os.makedirs(deck_server.RING_DIR, exist_ok=True)

            # Put first 7 bands in deck_state.json, remaining 7 + unknown in decoded_cells.json
            state_cells = []
            decoded_cells = []
            all_cells = []
            for idx, (band, lo, hi, f_low, ul_off) in enumerate(ALL_14_BANDS):
                mid = (lo + hi) // 2
                cell = {"pci": 100 + idx, "earfcn": mid, "rsrp": -78 - idx, "src": "diag"}
                all_cells.append((band, mid, cell))
                if idx < 7:
                    state_cells.append(dict(cell))
                else:
                    decoded_cells.append(dict(cell))
            decoded_cells.append({"pci": 999, "earfcn": 99999, "rsrp": -95, "src": "diag"})

            with open(os.path.join(tmpdir, "deck_state.json"), "w") as fh:
                json.dump({"lte": "LIVE", "lte_cells": state_cells}, fh)
            with open(os.path.join(tmpdir, "decoded_cells.json"), "w") as fh:
                json.dump(decoded_cells, fh)

            conn = _create_rf_db(db_path)
            now = time.time()
            for offset_min in (10, 5, 1):
                conn.execute(
                    "INSERT INTO cells VALUES (?,?,?)",
                    (now - offset_min * 60, 0, json.dumps([c for _, _, c in all_cells])),
                )
            conn.commit()
            conn.close()

            s2 = deck_server.s2_bundle()
            field = deck_server.field_bundle()

            s2_by_pci = {c["pci"]: c for c in s2["state"]["lte_cells"]}
            field_by_key = {item["k"]: item for item in field["keys"]}

            for idx, (band, lo, hi, f_low, ul_off) in enumerate(ALL_14_BANDS):
                mid = (lo + hi) // 2
                pci = 100 + idx
                expected_dl = round(f_low + 0.1 * (mid - lo), 1)
                expected_ul = round(expected_dl + ul_off, 1)

                cell = s2_by_pci[pci]
                # Additive: original fields preserved
                self.assertEqual(cell["earfcn"], mid)
                self.assertEqual(cell["rsrp"], -78 - idx)
                self.assertEqual(cell["src"], "diag")
                # Enriched fields match 3GPP table and field_bundle()
                self.assertEqual(cell["band"], band)
                self.assertEqual(cell["dl_mhz"], expected_dl)
                self.assertEqual(cell["ul_mhz"], expected_ul)

                fk = f"L:{pci}:{mid}"
                self.assertIn(fk, field_by_key)
                self.assertEqual(field_by_key[fk]["mhz"], cell["dl_mhz"])

            # Unknown EARFCN produces explicit None (JSON null)
            unknown = s2_by_pci[999]
            self.assertIsNone(unknown["band"])
            self.assertIsNone(unknown["dl_mhz"])
            self.assertIsNone(unknown["ul_mhz"])
            encoded = json.dumps(unknown)
            self.assertIn('"band": null', encoded)
            self.assertIn('"dl_mhz": null', encoded)
            self.assertIn('"ul_mhz": null', encoded)
        finally:
            deck_server.SENT = orig_sent
            deck_server.RFDB = orig_rfdb
            deck_server.RING_DIR = orig_ring
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestIndexHtmlStaticAndEs5(unittest.TestCase):
    """Verify ES5 syntax, no hardcoded mapBin(1950), and consistent Band A labels."""

    def test_no_hardcoded_boot_1950_and_labels_updated(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn("mapBin(1950)", html)
        self.assertIn("BAND A · LTE 600-2700 MHz", html)
        self.assertNotIn("BAND A · LTE 700-2600 MHz", html)
        self.assertNotIn("LTE 700-2600", html)

    def test_inline_scripts_parse_and_new_helpers_strict_es5(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, flags=re.S)
        self.assertGreater(len(scripts), 0)
        full_js = "\n".join(scripts)

        # Verify valid JS syntax using node --check
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
            tf.write(full_js)
            js_path = tf.name
        try:
            res = subprocess.run(
                ["node", "--check", js_path], capture_output=True, text=True, check=False
            )
            self.assertEqual(res.returncode, 0, f"JS syntax error: {res.stderr}")
        finally:
            os.unlink(js_path)

        # Verify strict ES5 in our modified LTE/scope functions (no let/const/=>/template literals)
        for fn_name in ("bandOf", "bandFreq", "lteCellRf", "isLteEmitter", "hudMapBin", "scopeX"):
            m = re.search(rf"function\s+{fn_name}\s*\([^)]*\)\s*\{{.*?\n\}}", full_js, flags=re.S)
            if not m:
                m = re.search(rf"function\s+{fn_name}\s*\([^)]*\)\s*\{{[^\n]*\}}", full_js)
            self.assertIsNotNone(m, f"Function {fn_name} not found")
            snippet = m.group(0)
            self.assertNotRegex(snippet, r"\b(let|const)\b")
            self.assertNotIn("=>", snippet)
            self.assertNotIn("`", snippet)

        # Verify no duplicate declarations for new/edited functions
        for fn_name in ("bandOf", "bandFreq", "lteCellRf", "isLteEmitter", "hudMapBin", "scopeX"):
            decls = re.findall(rf"\bfunction\s+{fn_name}\s*\(", full_js)
            self.assertEqual(len(decls), 1, f"Expected 1 declaration of {fn_name}, found {len(decls)}")


class _StaticDeckHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
class TestLteScopeBrowser(unittest.TestCase):
    """End-to-end headless Chromium verification of LTE enrichment and scope mapping."""

    @classmethod
    def setUpClass(cls):
        cls.httpd = socketserver.TCPServer(("127.0.0.1", 0), _StaticDeckHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _stub_routes(self, page, s2_payload):
        def handle_route(route):
            url = route.request.url
            if "/api/s2" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(s2_payload),
                )
            elif "/api/hists" in url or "/api/meta" in url or "/api/ins" in url:
                route.fulfill(status=200, content_type="application/json", body="{}")
            elif "/api/field_prov" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "fix_n": 0,
                            "streak": 1,
                            "nofix_n": 1,
                            "last_fix_ts": None,
                            "ring_n": 0,
                            "talk_n": 0,
                            "alerts_n": 0,
                        }
                    ),
                )
            else:
                route.continue_()

        page.route("**/api/**", handle_route)

    def test_all_14_bands_parity_scope_bins_boot_and_fallback(self):
        now = time.time()
        s2_payload = {
            "ts": now,
            "state": {
                "lte": "LIVE",
                "wifi": "LIVE",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "sdcard": "OK",
                "wifi_networks": 2,
                "lte_cells": [
                    {
                        "pci": 104,
                        "earfcn": 2110,
                        "rsrp": -72,
                        "band": "B4",
                        "dl_mhz": 2126.0,
                        "ul_mhz": 1726.0,
                        "t": now,
                        "src": "diag",
                    },
                    {
                        "pci": 107,
                        "earfcn": 3100,
                        "rsrp": -75,
                        "band": "B7",
                        "dl_mhz": 2655.0,
                        "ul_mhz": 2535.0,
                        "t": now,
                        "src": "diag",
                    },
                    {
                        "pci": 141,
                        "earfcn": 40620,
                        "rsrp": -70,
                        "band": "B41",
                        "dl_mhz": 2593.0,
                        "ul_mhz": 2593.0,
                        "t": now,
                        "src": "diag",
                    },
                    {
                        "pci": 171,
                        "earfcn": 68761,
                        "rsrp": -80,
                        "band": "B71",
                        "dl_mhz": 634.5,
                        "ul_mhz": 680.5,
                        "t": now,
                        "src": "diag",
                    },
                    {
                        "pci": 199,
                        "earfcn": 99999,
                        "rsrp": -90,
                        "band": None,
                        "dl_mhz": None,
                        "ul_mhz": None,
                        "t": now,
                        "src": "diag",
                    },
                ],
            },
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "Lab24G",
                    "chan": 6,
                    "mhz": 2437,
                    "rssi": -58,
                    "cipher": "WPA2",
                    "first": now - 600,
                    "last": now,
                },
                {
                    "bssid": "aa:bb:cc:dd:ee:02",
                    "ssid": "Lab5G",
                    "chan": 149,
                    "mhz": 5745,
                    "rssi": -62,
                    "cipher": "WPA3",
                    "first": now - 600,
                    "last": now,
                },
            ],
            "ring": [],
        }

        errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
            )
            page = browser.new_page(viewport={"width": 1920, "height": 1200})
            page.on("pageerror", lambda err: errors.append(str(err)))
            self._stub_routes(page, s2_payload)
            page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
            page.wait_for_function("typeof window.hudMapBin === 'function' && typeof window.__bootMapBin === 'function'")

            # Feed boot data and verify loadBootData() places LTE cells at resolved Band A bins
            boot_emit = page.evaluate(
                """(payload) => {
                    window.bootFeed(payload);
                    return window.__bootEmit || [];
                }""",
                s2_payload,
            )
            by_lbl = {e["lbl"]: e["bin"] for e in boot_emit}
            # B71 (634.5 MHz) -> bin 2, B4 (2126 MHz) -> bin 21, B41 (2593 MHz) -> bin 27, B7 (2655 MHz) -> bin 27
            self.assertIn("LTE PCI 171", by_lbl)
            self.assertIn("LTE PCI 104", by_lbl)
            self.assertIn("LTE PCI 141", by_lbl)
            self.assertIn("LTE PCI 107", by_lbl)
            self.assertNotEqual(by_lbl["LTE PCI 171"], 19)
            self.assertNotEqual(by_lbl["LTE PCI 104"], 19)
            self.assertNotEqual(by_lbl["LTE PCI 141"], 19)
            self.assertNotEqual(by_lbl["LTE PCI 107"], 19)
            for pci_lbl in ("LTE PCI 171", "LTE PCI 104", "LTE PCI 141", "LTE PCI 107"):
                self.assertGreaterEqual(by_lbl[pci_lbl], 2)
                self.assertLessEqual(by_lbl[pci_lbl], 28)
            self.assertGreaterEqual(by_lbl["Lab24G"], 32)
            self.assertLessEqual(by_lbl["Lab24G"], 68)
            self.assertGreaterEqual(by_lbl["Lab5G"], 72)
            self.assertLessEqual(by_lbl["Lab5G"], 116)

            # Verify all 14 bands client fallback matches server earfcn_info()
            client_14 = page.evaluate(
                """(bands) => {
                    var res = [];
                    for (var i = 0; i < bands.length; i++) {
                        var e = bands[i][1];
                        var bd = bandOf(e);
                        var fr = bandFreq(bd, e);
                        var hudB = hudMapBin(fr ? parseFloat(fr.dl) : 1950, true);
                        var bootB = window.__bootMapBin(fr ? parseFloat(fr.dl) : 1950, true);
                        res.push({band: bd, fr: fr, hudB: hudB, bootB: bootB});
                    }
                    return res;
                }""",
                [[b, (lo + hi) // 2] for b, lo, hi, _, _ in ALL_14_BANDS],
            )
            for idx, (band, lo, hi, _, _) in enumerate(ALL_14_BANDS):
                mid = (lo + hi) // 2
                srv = deck_server.earfcn_info(mid)
                cli = client_14[idx]
                self.assertEqual(cli["band"], srv["band"])
                self.assertEqual(float(cli["fr"]["dl"]), srv["dl_mhz"])
                self.assertEqual(float(cli["fr"]["ul"]), srv["ul_mhz"])
                self.assertGreaterEqual(cli["hudB"], 2)
                self.assertLessEqual(cli["hudB"], 28)
                self.assertEqual(cli["hudB"], cli["bootB"])

            # Verify specific acceptance-criteria carriers on both hudMapBin() and mapBin()
            bins_check = page.evaluate(
                """() => ({
                    b4_hud: hudMapBin(2126.0, true),
                    b4_boot: window.__bootMapBin(2126.0, true),
                    b7_hud: hudMapBin(2655.0, true),
                    b7_boot: window.__bootMapBin(2655.0, true),
                    b41_hud: hudMapBin(2593.0, true),
                    b41_boot: window.__bootMapBin(2593.0, true),
                    b41_low_hud: hudMapBin(2496.0, true),
                    b41_low_boot: window.__bootMapBin(2496.0, true),
                    w24_low_hud: hudMapBin(2412, false),
                    w24_low_boot: window.__bootMapBin(2412, false),
                    w24_hi_hud: hudMapBin(2484, false),
                    w24_hi_boot: window.__bootMapBin(2484, false),
                    w5_low_hud: hudMapBin(5180, false),
                    w5_low_boot: window.__bootMapBin(5180, false),
                    w5_hi_hud: hudMapBin(5825, false),
                    w5_hi_boot: window.__bootMapBin(5825, false),
                })"""
            )
            for k in ("b4_hud", "b4_boot", "b7_hud", "b7_boot", "b41_hud", "b41_boot", "b41_low_hud", "b41_low_boot"):
                self.assertGreaterEqual(bins_check[k], 2, k)
                self.assertLessEqual(bins_check[k], 28, k)
            for k in ("w24_low_hud", "w24_low_boot", "w24_hi_hud", "w24_hi_boot"):
                self.assertGreaterEqual(bins_check[k], 32, k)
                self.assertLessEqual(bins_check[k], 68, k)
            for k in ("w5_low_hud", "w5_low_boot", "w5_hi_hud", "w5_hi_boot"):
                self.assertGreaterEqual(bins_check[k], 72, k)
                self.assertLessEqual(bins_check[k], 116, k)

            # Verify legacy fallback (no server band/dl_mhz/ul_mhz) & server-first precedence
            rf_check = page.evaluate(
                """() => ({
                    legacy_b41: lteCellRf({pci: 1, earfcn: 40620}),
                    server_override: lteCellRf({pci: 2, earfcn: 2110, band: "B66", dl_mhz: 2150.5, ul_mhz: 1750.5}),
                    unknown: lteCellRf({pci: 3, earfcn: 99999, band: null, dl_mhz: null, ul_mhz: null}),
                })"""
            )
            self.assertEqual(rf_check["legacy_b41"]["band"], "B41")
            self.assertEqual(rf_check["legacy_b41"]["fr"], {"dl": "2593.0", "ul": "2593.0"})
            self.assertEqual(rf_check["server_override"]["band"], "B66")
            self.assertEqual(rf_check["server_override"]["fr"], {"dl": "2150.5", "ul": "1750.5"})
            self.assertEqual(rf_check["unknown"]["band"], "?")
            self.assertIsNone(rf_check["unknown"]["fr"])
            self.assertIsNone(rf_check["unknown"]["mhz"])

            # Verify normContacts() and renderLte() output on the live page
            contacts = page.evaluate(
                """(payload) => {
                    M = payload;
                    setView("lte");
                    render();
                    return normContacts();
                }""",
                s2_payload,
            )
            by_key = {c["key"]: c for c in contacts}
            self.assertEqual(by_key["L:104:2110"]["mhz"], 2126.0)
            self.assertIn("B4 2126.0/1726.0 MHz", by_key["L:104:2110"]["freq"])
            self.assertEqual(by_key["L:107:3100"]["mhz"], 2655.0)
            self.assertIn("B7 2655.0/2535.0 MHz", by_key["L:107:3100"]["freq"])
            self.assertEqual(by_key["L:141:40620"]["mhz"], 2593.0)
            self.assertIn("B41 2593.0/2593.0 MHz", by_key["L:141:40620"]["freq"])
            self.assertEqual(by_key["L:171:68761"]["mhz"], 634.5)
            self.assertIn("B71 634.5/680.5 MHz", by_key["L:171:68761"]["freq"])
            self.assertIn("? / 99999", by_key["L:199:99999"]["freq"])

            lte_text = page.locator("#lteCells").text_content()
            self.assertIn("B4 2126.0/1726.0 MHz", lte_text)
            self.assertIn("B7 2655.0/2535.0 MHz", lte_text)
            self.assertIn("B41 2593.0/2593.0 MHz", lte_text)
            self.assertIn("B71 634.5/680.5 MHz", lte_text)
            self.assertIn("PCI 199 - EARFCN 99999 (?)", lte_text)

            browser.close()

        self.assertEqual(errors, [], f"Unexpected browser page errors: {errors}")


if __name__ == "__main__":
    unittest.main()
