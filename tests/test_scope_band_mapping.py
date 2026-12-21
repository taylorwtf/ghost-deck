#!/usr/bin/env python3
"""Unit and regression tests for unified scope band mapping and sweep cursor inverse."""

import functools
import json
import re
import shutil
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_boot_lte_peaks import _extract_function_full
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _make_field_payload,
)
from tests.test_terrain_and_boot_perf import _extract_function_body


class TestScopeBandMappingUnitAndES5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        m_bands = re.search(r"var SCOPE_BANDS=\{.*?\};", cls.html, re.S)
        assert m_bands is not None, "SCOPE_BANDS definition not found in deck/index.html"
        cls.scope_bands_src = m_bands.group(0)
        cls.scope_map_bin_src = _extract_function_full(cls.html, "function scopeMapBin(mhz,kind,bins)")
        cls.scope_bin_to_mhz_src = _extract_function_full(cls.html, "function scopeBinToMhz(bin,bins)")
        cls.hud_map_bin_src = _extract_function_full(cls.html, "function hudMapBin(mhz,kind)")
        cls.map_bin_src = _extract_function_full(cls.html, "function mapBin(mhz,kind)")
        cls.hud_scope_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.tick_body = _extract_function_body(cls.html, "function tick()")
        cls.load_boot_body = _extract_function_body(cls.html, "function loadBootData(d)")

    def _run_node(self, script_tail):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        driver = (
            "var HUD_BINS = 120, BINS = 120;\n"
            + self.scope_bands_src
            + "\n"
            + self.scope_map_bin_src
            + "\n"
            + self.scope_bin_to_mhz_src
            + "\n"
            + self.hud_map_bin_src
            + "\n"
            + self.map_bin_src
            + "\n"
            + script_tail
        )
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(proc.stdout.strip())

    def test_dead_scopeX_removed_and_axis_labels_updated(self):
        self.assertNotIn("function scopeX(", self.html)
        self.assertNotIn("700-2600", self.html)
        self.assertIn("BAND A · LTE 700-2700 MHz", self.hud_scope_body)
        self.assertIn("BAND A · LTE 700-2700 MHz", self.tick_body)
        self.assertIn("LTE 700-2700", self.tick_body)

    def test_renderers_use_shared_helpers_and_guard_lte_band_tag(self):
        self.assertIn("scopeBinToMhz(sBin,HUD_BINS)", self.hud_scope_body)
        self.assertIn("scopeBinToMhz(sBin,BINS)", self.tick_body)
        self.assertIn('c0.type==="LTE CELL"?"lte":"wifi"', self.hud_scope_body)
        self.assertIn('p2.c.type==="LTE CELL"?"":', self.hud_scope_body)
        self.assertIn('mapBin(wf[i].mhz||2437,"wifi")', self.load_boot_body)
        self.assertIn('mapBin(lmhz,"lte")', self.load_boot_body)

    def test_chrome_56_es5_compliance(self):
        targets = [
            ("SCOPE_BANDS", self.scope_bands_src),
            ("scopeMapBin", self.scope_map_bin_src),
            ("scopeBinToMhz", self.scope_bin_to_mhz_src),
            ("hudMapBin", self.hud_map_bin_src),
            ("mapBin", self.map_bin_src),
            ("hudScopeLoop", self.hud_scope_body),
            ("tick", self.tick_body),
            ("loadBootData", self.load_boot_body),
        ]
        for name, src in targets:
            self.assertNotRegex(src, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", src, f"Arrow function in {name}")
            self.assertNotIn("`", src, f"Template literal in {name}")
            self.assertNotIn("?.", src, f"Optional chaining in {name}")
            self.assertNotIn("??", src, f"Nullish coalescing in {name}")

    def test_band_routing_for_lte_and_wifi_carriers(self):
        lte_cases = [
            ("B71", 703.0),
            ("B5", 879.0),
            ("B3", 1805.0),
            ("B2", 1930.0),
            ("B1", 2110.0),
            ("B41_low", 2496.0),
            ("B38", 2570.0),
            ("B41_mid", 2593.0),
            ("B7_low", 2620.0),
            ("B7_high", 2634.9),
            ("B41_high", 2690.0),
        ]
        wifi_2g_cases = [
            ("ch1", 2412.0),
            ("ch6", 2437.0),
            ("ch11", 2462.0),
        ]
        wifi_5g_cases = [
            ("ch36", 5180.0),
            ("ch149", 5745.0),
            ("ch177", 5885.0),
        ]
        res = self._run_node(
            f"""
            var lte = {json.dumps(lte_cases)};
            var w2 = {json.dumps(wifi_2g_cases)};
            var w5 = {json.dumps(wifi_5g_cases)};
            var out = {{lte: [], w2: [], w5: [], fallback: {{}}}};
            for (var i = 0; i < lte.length; i++) {{
                var bH = hudMapBin(lte[i][1], "lte");
                var bB = mapBin(lte[i][1], "lte");
                out.lte.push({{name: lte[i][0], mhz: lte[i][1], bH: bH, bB: bB, inv: scopeBinToMhz(bH, 120)}});
            }}
            for (var j = 0; j < w2.length; j++) {{
                var bH2 = hudMapBin(w2[j][1], "wifi");
                var bB2 = mapBin(w2[j][1], "wifi");
                out.w2.push({{name: w2[j][0], mhz: w2[j][1], bH: bH2, bB: bB2, inv: scopeBinToMhz(bH2, 120)}});
            }}
            for (var k = 0; k < w5.length; k++) {{
                var bH5 = hudMapBin(w5[k][1], "wifi");
                var bB5 = mapBin(w5[k][1], "wifi");
                out.w5.push({{name: w5[k][0], mhz: w5[k][1], bH: bH5, bB: bB5, inv: scopeBinToMhz(bH5, 120)}});
            }}
            out.fallback.lteLow = scopeMapBin(1930.0, undefined, 120);
            out.fallback.wifi2 = scopeMapBin(2437.0, undefined, 120);
            out.fallback.wifi5 = scopeMapBin(5745.0, undefined, 120);
            console.log(JSON.stringify(out));
            """
        )

        half_bin_a = (2700.0 - 700.0) / 26.0 / 2.0
        half_bin_b = (2485.0 - 2400.0) / 36.0 / 2.0
        half_bin_c = (5885.0 - 5150.0) / 44.0 / 2.0

        seen_high_bins = set()
        for row in res["lte"]:
            self.assertEqual(row["bH"], row["bB"], f"HUD/boot mismatch for {row['name']}")
            self.assertTrue(
                2 <= row["bH"] <= 28,
                f"LTE {row['name']} ({row['mhz']} MHz) must route to Band A [2..28], got bin {row['bH']}",
            )
            if row["bH"] >= 25:
                seen_high_bins.add(row["bH"])
            err = abs(row["inv"] - row["mhz"])
            self.assertLessEqual(
                err,
                half_bin_a + 1e-9,
                f"Band A round-trip error {err:.3f} MHz exceeds half-bin {half_bin_a:.3f} MHz for {row['name']}",
            )
        # Bins 25, 26, 27, 28 must all be reachable by high-band LTE carriers
        self.assertEqual(seen_high_bins, {25, 26, 27, 28})

        for row in res["w2"]:
            self.assertEqual(row["bH"], row["bB"], f"HUD/boot mismatch for Wi-Fi {row['name']}")
            self.assertTrue(
                32 <= row["bH"] <= 68,
                f"Wi-Fi {row['name']} ({row['mhz']} MHz) must route to Band B [32..68], got bin {row['bH']}",
            )
            err = abs(row["inv"] - row["mhz"])
            self.assertLessEqual(
                err,
                half_bin_b + 1e-9,
                f"Band B round-trip error {err:.3f} MHz exceeds half-bin {half_bin_b:.3f} MHz for {row['name']}",
            )

        for row in res["w5"]:
            self.assertEqual(row["bH"], row["bB"], f"HUD/boot mismatch for Wi-Fi {row['name']}")
            self.assertTrue(
                72 <= row["bH"] <= 116,
                f"Wi-Fi {row['name']} ({row['mhz']} MHz) must route to Band C [72..116], got bin {row['bH']}",
            )
            err = abs(row["inv"] - row["mhz"])
            self.assertLessEqual(
                err,
                half_bin_c + 1e-9,
                f"Band C round-trip error {err:.3f} MHz exceeds half-bin {half_bin_c:.3f} MHz for {row['name']}",
            )

        # Frequency fallback when kind is omitted
        self.assertTrue(2 <= res["fallback"]["lteLow"] <= 28)
        self.assertTrue(32 <= res["fallback"]["wifi2"] <= 68)
        self.assertTrue(72 <= res["fallback"]["wifi5"] <= 116)

    def test_gutter_bins_clamped_and_round_trip_monotonic(self):
        res = self._run_node(
            """
            var gutters = [0, 1, 2, 28, 29, 30, 31, 32, 68, 69, 70, 71, 72, 116, 117, 118, 119];
            var out = {gutters: {}, nanBin: scopeMapBin(NaN, "lte", 120), nanMhz: scopeBinToMhz(NaN, 120)};
            for (var i = 0; i < gutters.length; i++) {
                out.gutters[gutters[i]] = scopeBinToMhz(gutters[i], 120);
            }
            console.log(JSON.stringify(out));
            """
        )
        g = res["gutters"]
        # Band A gutters & edges
        self.assertEqual(g["0"], 700)
        self.assertEqual(g["1"], 700)
        self.assertEqual(g["2"], 700)
        self.assertEqual(g["28"], 2700)
        self.assertEqual(g["29"], 2700)
        # Band B gutters & edges
        self.assertEqual(g["30"], 2400)
        self.assertEqual(g["31"], 2400)
        self.assertEqual(g["32"], 2400)
        self.assertEqual(g["68"], 2485)
        self.assertEqual(g["69"], 2485)
        # Band C gutters & edges
        self.assertEqual(g["70"], 5150)
        self.assertEqual(g["71"], 5150)
        self.assertEqual(g["72"], 5150)
        self.assertEqual(g["116"], 5885)
        self.assertEqual(g["117"], 5885)
        self.assertEqual(g["118"], 5885)
        self.assertEqual(g["119"], 5885)
        # NaN safety
        self.assertEqual(res["nanBin"], 2)
        self.assertTrue(res["nanMhz"] in (700, 2400, 5150))


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestScopeBandMappingBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_boot_and_hud_scopes_place_lte_b7_in_band_a_with_updated_labels(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        now = int(time.time())
        field_data = _make_field_payload()
        stage2_data = {
            "state": {
                "wifi": "LIVE",
                "lte": "LIVE",
                "ble": "STANDBY",
                "gnss": "LIVE",
                "rtl_sdr": "STANDBY",
                "sdcard": "LIVE",
                "wifi_networks": 2,
                "lte_cells": [
                    {"pci": 701, "earfcn": 2000, "rsrp": -64, "t": now},
                    {"pci": 701, "earfcn": 2149, "rsrp": -72, "t": now},
                ],
            },
            "watchdog": {},
            "wifi": [
                {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "CORP-2G", "rssi": -52, "mhz": 2437, "chan": 6, "first": now, "last": now},
                {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "CORP-5G", "rssi": -58, "mhz": 5745, "chan": 149, "first": now, "last": now},
            ],
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": 2,
            "gnss_n": 1,
        }

        def handle_route(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2_data))
            elif "/api/field" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(field_data))
            elif "/api/" in url:
                route.fulfill(status=200, content_type="application/json", body="{}")
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.add_init_script(
            """
            (function() {
                window.__canvasTexts = {bootCanvas: [], hudScopeC: []};
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text) {
                    var id = this.canvas && this.canvas.id;
                    if (id === 'bootCanvas' || id === 'hudScopeC') {
                        window.__canvasTexts[id].push(String(text));
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1700)
            boot_texts = page.evaluate("Array.from(new Set(window.__canvasTexts.bootCanvas))")
            self.assertEqual(errors, [], f"Unexpected boot page errors: {errors}")
            self.assertIn("BAND A · LTE 700-2700 MHz", boot_texts)
            self.assertIn("LTE PCI 701", boot_texts)
            self.assertNotIn("LTE PCI 701 2G", boot_texts)

            page.locator("#enterB").click()
            page.wait_for_timeout(700)
            hud_info = page.evaluate(
                """() => ({
                    texts: Array.from(new Set(window.__canvasTexts.hudScopeC)),
                    peaks: (window.HUD_PEAKS || []).map(function(p) {
                        return {type: p.c.type, id: p.c.id, mhz: p.c.mhz, bn: p.bn};
                    })
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected HUD page errors: {errors}")
            self.assertIn("BAND A · LTE 700-2700 MHz", hud_info["texts"])
            self.assertNotIn("PCI 701 2G", hud_info["texts"])

            lte_peaks = [p for p in hud_info["peaks"] if p["type"] == "LTE CELL"]
            self.assertEqual(len(lte_peaks), 2)
            for p in lte_peaks:
                self.assertGreaterEqual(p["mhz"], 2620.0)
                self.assertTrue(
                    2 <= p["bn"] <= 28,
                    f"Expected LTE B7 peak in Band A [2..28], got bin {p['bn']}",
                )
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
