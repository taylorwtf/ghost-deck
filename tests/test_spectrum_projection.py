#!/usr/bin/env python3
"""Regression tests for the shared ES5 spectrum projection module (SPEC_PROJ)."""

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


def _extract_spec_proj(html):
    return _extract_function_full(html, "var SPEC_PROJ=(function()") + ")();"


class TestSpectrumProjectionStaticAndNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.spec_proj_src = _extract_spec_proj(cls.html)
        cls.hud_map_src = _extract_function_full(cls.html, "function hudMapBin(mhz,radio)")
        cls.boot_map_src = _extract_function_full(cls.html, "function mapBin(mhz)")
        cls.hud_loop_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.boot_tick_body = _extract_function_body(cls.html, "function tick()")
        cls.load_boot_body = _extract_function_body(cls.html, "function loadBootData(d)")

    def _run_node(self, script_tail):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        driver = (
            self.spec_proj_src
            + "\n"
            + self.hud_map_src
            + "\n"
            + self.boot_map_src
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

    def test_strict_es5_syntax_across_projection_module_and_callers(self):
        targets = [
            ("SPEC_PROJ", self.spec_proj_src),
            ("hudMapBin", self.hud_map_src),
            ("mapBin", self.boot_map_src),
            ("hudScopeLoop", self.hud_loop_body),
            ("tick", self.boot_tick_body),
            ("loadBootData", self.load_boot_body),
        ]
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]
        for name, src in targets:
            for pattern, label in forbidden:
                self.assertIsNone(
                    re.search(pattern, src),
                    f"ES5 violation ({label}) found in {name}",
                )

    def test_shared_module_wired_into_hud_and_boot_views(self):
        self.assertIn("SPEC_PROJ.binToMhz(sBin)", self.hud_loop_body)
        self.assertIn("SPEC_PROJ.calloutTag(", self.hud_loop_body)
        self.assertIn("hudMapBin(c0.mhz||2437,c0.type)", self.hud_loop_body)
        self.assertIn("SPEC_PROJ.BANDS[0].label", self.hud_loop_body)

        self.assertIn("SPEC_PROJ.binToMhz(sBin)", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.calloutTag(", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.BANDS[0].label", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.BANDS[0].compactLabel", self.boot_tick_body)
        self.assertIn('mapBin(wf[i].mhz||2437,"wifi")', self.load_boot_body)
        self.assertIn('mapBin(lmhz,"lte")', self.load_boot_body)
        self.assertNotIn("700-2600", self.html)

    def test_band_table_metadata_and_axis_labels(self):
        res = self._run_node("console.log(JSON.stringify({bins: SPEC_PROJ.BINS, bands: SPEC_PROJ.BANDS}));")
        self.assertEqual(res["bins"], 120)
        bands = res["bands"]
        self.assertEqual(len(bands), 3)

        self.assertEqual(bands[0]["radio"], "lte")
        self.assertEqual((bands[0]["divStart"], bands[0]["divEnd"]), (0, 30))
        self.assertEqual((bands[0]["padMin"], bands[0]["padMax"]), (2, 28))
        self.assertEqual((bands[0]["minMhz"], bands[0]["maxMhz"]), (700, 2690))
        self.assertEqual(bands[0]["label"], "BAND A · LTE 700-2690 MHz")
        self.assertEqual(bands[0]["compactLabel"], "LTE 700-2690")

        self.assertEqual(bands[1]["radio"], "wifi")
        self.assertEqual((bands[1]["divStart"], bands[1]["divEnd"]), (30, 70))
        self.assertEqual((bands[1]["padMin"], bands[1]["padMax"]), (32, 68))
        self.assertEqual((bands[1]["minMhz"], bands[1]["maxMhz"]), (2400, 2485))

        self.assertEqual(bands[2]["radio"], "wifi")
        self.assertEqual((bands[2]["divStart"], bands[2]["divEnd"]), (70, 120))
        self.assertEqual((bands[2]["padMin"], bands[2]["padMax"]), (72, 116))
        self.assertEqual((bands[2]["minMhz"], bands[2]["maxMhz"]), (5150, 5885))

    def test_lte_carriers_project_into_band_a_and_reach_bins_25_to_28(self):
        script = """
        var cases = [
            {name: "B12", mhz: 734},
            {name: "B2", mhz: 1960},
            {name: "B40_low", mhz: 2350},
            {name: "B40_high", mhz: 2390},
            {name: "B41_low", mhz: 2498},
            {name: "B41_mid", mhz: 2540},
            {name: "B41_high", mhz: 2595},
            {name: "B7", mhz: 2655}
        ];
        var out = {};
        for (var i = 0; i < cases.length; i++) {
            var c = cases[i];
            out[c.name] = {
                hud: hudMapBin(c.mhz, "LTE CELL"),
                boot: mapBin(c.mhz, "lte")
            };
        }
        var highBins = {};
        for (var f = 2380; f <= 2690; f += 5) {
            highBins[SPEC_PROJ.mapBin(f, "lte")] = true;
        }
        console.log(JSON.stringify({out: out, highBins: Object.keys(highBins).map(Number).sort(function(a,b){return a-b;})}));
        """
        res = self._run_node(script)
        for name, bins in res["out"].items():
            self.assertEqual(bins["hud"], bins["boot"], f"HUD/Boot mismatch for {name}")
            self.assertGreaterEqual(bins["hud"], 2, f"{name} below Band A padMin")
            self.assertLessEqual(bins["hud"], 28, f"{name} outside Band A padMax")
        for expected_bin in (25, 26, 27, 28):
            self.assertIn(expected_bin, res["highBins"], f"Band A bin {expected_bin} unreachable")

    def test_wifi_routing_and_frequency_fallback(self):
        script = """
        console.log(JSON.stringify({
            w24_hud: hudMapBin(2437, "WIFI BSS"),
            w24_boot: mapBin(2437, "wifi"),
            w5_hud: hudMapBin(5180, "WIFI BSS"),
            w5_boot: mapBin(5180, "wifi"),
            fb_lte: mapBin(1960),
            fb_24: mapBin(2437),
            fb_5: mapBin(5500)
        }));
        """
        res = self._run_node(script)
        self.assertEqual(res["w24_hud"], res["w24_boot"])
        self.assertTrue(32 <= res["w24_hud"] <= 68)
        self.assertEqual(res["w5_hud"], res["w5_boot"])
        self.assertTrue(72 <= res["w5_hud"] <= 116)
        self.assertTrue(2 <= res["fb_lte"] <= 28)
        self.assertTrue(32 <= res["fb_24"] <= 68)
        self.assertTrue(72 <= res["fb_5"] <= 116)

    def test_inverse_cursor_round_trip_within_half_bin_and_margin_clamping(self):
        script = """
        var maxErr = {A: 0, B: 0, C: 0};
        var f, b, inv, err;
        for (f = 700; f <= 2690; f += 5) {
            b = SPEC_PROJ.mapBin(f, "lte");
            inv = SPEC_PROJ.binToMhz(b);
            err = Math.abs(inv - f);
            if (err > maxErr.A) maxErr.A = err;
        }
        for (f = 2400; f <= 2485; f += 1) {
            b = SPEC_PROJ.mapBin(f, "wifi");
            inv = SPEC_PROJ.binToMhz(b);
            err = Math.abs(inv - f);
            if (err > maxErr.B) maxErr.B = err;
        }
        for (f = 5150; f <= 5885; f += 5) {
            b = SPEC_PROJ.mapBin(f, "wifi");
            inv = SPEC_PROJ.binToMhz(b);
            err = Math.abs(inv - f);
            if (err > maxErr.C) maxErr.C = err;
        }
        var margins = {
            b0: SPEC_PROJ.binToMhz(0),
            b1: SPEC_PROJ.binToMhz(1),
            b2: SPEC_PROJ.binToMhz(2),
            b28: SPEC_PROJ.binToMhz(28),
            b29: SPEC_PROJ.binToMhz(29),
            b30: SPEC_PROJ.binToMhz(30),
            b31: SPEC_PROJ.binToMhz(31),
            b32: SPEC_PROJ.binToMhz(32),
            b68: SPEC_PROJ.binToMhz(68),
            b69: SPEC_PROJ.binToMhz(69),
            b70: SPEC_PROJ.binToMhz(70),
            b71: SPEC_PROJ.binToMhz(71),
            b72: SPEC_PROJ.binToMhz(72),
            b116: SPEC_PROJ.binToMhz(116),
            b117: SPEC_PROJ.binToMhz(117),
            b119: SPEC_PROJ.binToMhz(119)
        };
        console.log(JSON.stringify({maxErr: maxErr, margins: margins}));
        """
        res = self._run_node(script)
        self.assertLessEqual(res["maxErr"]["A"], 0.5 * (1990.0 / 26.0) + 1e-9)
        self.assertLessEqual(res["maxErr"]["B"], 0.5 * (85.0 / 36.0) + 1e-9)
        self.assertLessEqual(res["maxErr"]["C"], 0.5 * (735.0 / 44.0) + 1e-9)

        m = res["margins"]
        self.assertEqual(m["b0"], 700)
        self.assertEqual(m["b1"], 700)
        self.assertEqual(m["b2"], 700)
        self.assertEqual(m["b28"], 2690)
        self.assertEqual(m["b29"], 2690)
        self.assertEqual(m["b30"], 2400)
        self.assertEqual(m["b31"], 2400)
        self.assertEqual(m["b32"], 2400)
        self.assertEqual(m["b68"], 2485)
        self.assertEqual(m["b69"], 2485)
        self.assertEqual(m["b70"], 5150)
        self.assertEqual(m["b71"], 5150)
        self.assertEqual(m["b72"], 5150)
        self.assertEqual(m["b116"], 5885)
        self.assertEqual(m["b117"], 5885)
        self.assertEqual(m["b119"], 5885)

    def test_callout_tag_deduplication_is_radio_aware(self):
        script = """
        console.log(JSON.stringify({
            nonDup: SPEC_PROJ.calloutTag("PCI 401", false, {radio: "LTE CELL", mhz: 2655, freq: "B7 2655.0/2590.0 MHz"}),
            lteHudWithFreq: SPEC_PROJ.calloutTag("PCI 401", true, {radio: "LTE CELL", mhz: 2655, bin: 28, freq: "B7 2655.0/2590.0 MHz"}),
            lteHudNoBand: SPEC_PROJ.calloutTag("PCI 401", true, {radio: "LTE CELL", mhz: 2498, bin: 25, freq: "? / 39650"}),
            lteBootByBin: SPEC_PROJ.calloutTag("LTE PCI 401", true, {bin: 27}),
            wifi24Hud: SPEC_PROJ.calloutTag("CORP-AP", true, {radio: "WIFI BSS", mhz: 2437, bin: 48}),
            wifi5Hud: SPEC_PROJ.calloutTag("CORP-AP", true, {radio: "WIFI BSS", mhz: 5180, bin: 74}),
            wifi24Boot: SPEC_PROJ.calloutTag("CORP-AP", true, {bin: 48}),
            wifi5Boot: SPEC_PROJ.calloutTag("CORP-AP", true, {bin: 74})
        }));
        """
        res = self._run_node(script)
        self.assertEqual(res["nonDup"], "PCI 401")
        self.assertEqual(res["lteHudWithFreq"], "PCI 401 B7")
        self.assertEqual(res["lteHudNoBand"], "PCI 401 LTE")
        self.assertEqual(res["lteBootByBin"], "LTE PCI 401 LTE")
        self.assertNotIn("2G", res["lteHudWithFreq"])
        self.assertNotIn("5G", res["lteHudWithFreq"])
        self.assertNotIn("2G", res["lteHudNoBand"])
        self.assertNotIn("5G", res["lteHudNoBand"])
        self.assertNotIn("2G", res["lteBootByBin"])
        self.assertNotIn("5G", res["lteBootByBin"])
        self.assertEqual(res["wifi24Hud"], "CORP-AP 2G")
        self.assertEqual(res["wifi5Hud"], "CORP-AP 5G")
        self.assertEqual(res["wifi24Boot"], "CORP-AP 2G")
        self.assertEqual(res["wifi5Boot"], "CORP-AP 5G")

    def test_callout_tag_maxlen_preserves_band_suffixes(self):
        script = """
        console.log(JSON.stringify({
            wifi5Lock: SPEC_PROJ.calloutTag("CORPORATE-WI", true, {radio: "WIFI BSS", mhz: 5180, bin: 74, maxLen: 11}),
            wifi2Lock: SPEC_PROJ.calloutTag("CORPORATE-WI", true, {radio: "WIFI BSS", mhz: 2437, bin: 48, maxLen: 11}),
            wifi2Norm: SPEC_PROJ.calloutTag("CORPORATE-WI", true, {radio: "WIFI BSS", mhz: 2437, bin: 48, maxLen: 12}),
            lteBandLock: SPEC_PROJ.calloutTag("CELL-TOWER-1", true, {radio: "LTE CELL", mhz: 2145, bin: 20, freq: "B66 2145.0/1745.0 MHz", maxLen: 11}),
            lteFallbackLock: SPEC_PROJ.calloutTag("CELL-TOWER-1", true, {radio: "LTE CELL", mhz: 2498, bin: 25, freq: "? / 39650", maxLen: 11}),
            nonDupLock: SPEC_PROJ.calloutTag("CORPORATE-WI", false, {radio: "WIFI BSS", mhz: 5180, bin: 74, maxLen: 11}),
            tinyMaxLen: SPEC_PROJ.calloutTag("CELL-TOWER-1", true, {radio: "LTE CELL", mhz: 2498, bin: 25, freq: "? / 39650", maxLen: 3}),
            noMaxLen: SPEC_PROJ.calloutTag("CORPORATE-WI", true, {radio: "WIFI BSS", mhz: 5180, bin: 74})
        }));
        """
        res = self._run_node(script)
        self.assertEqual(res["wifi5Lock"], "CORPORAT 5G")
        self.assertLessEqual(len(res["wifi5Lock"]), 11)
        self.assertEqual(res["wifi2Lock"], "CORPORAT 2G")
        self.assertLessEqual(len(res["wifi2Lock"]), 11)
        self.assertEqual(res["wifi2Norm"], "CORPORATE 2G")
        self.assertLessEqual(len(res["wifi2Norm"]), 12)
        self.assertEqual(res["lteBandLock"], "CELL-TO B66")
        self.assertLessEqual(len(res["lteBandLock"]), 11)
        self.assertEqual(res["lteFallbackLock"], "CELL-TO LTE")
        self.assertLessEqual(len(res["lteFallbackLock"]), 11)
        self.assertEqual(res["nonDupLock"], "CORPORATE-W")
        self.assertEqual(res["tinyMaxLen"], "C LTE")
        self.assertEqual(res["noMaxLen"], "CORPORATE-WI 5G")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestSpectrumProjectionBrowser(unittest.TestCase):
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

    def test_boot_and_hud_plot_high_band_lte_in_band_a_with_accurate_labels(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        now_ts = int(time.time())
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
                    {"pci": 401, "earfcn": 2250, "rsrp": -62, "t": now_ts},  # B12 ~724 MHz
                    {"pci": 401, "earfcn": 2100, "rsrp": -64, "t": now_ts},  # B7 2630 MHz (duplicate PCI)
                ],
            },
            "watchdog": {},
            "wifi": [
                {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "CORP-AP", "rssi": -46, "mhz": 2437, "chan": 6, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "CORP-AP", "rssi": -50, "mhz": 5180, "chan": 36, "first": now_ts - 60, "last": now_ts},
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
                window.__bootCanvasTexts = [];
                window.__hudCanvasTexts = [];
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text) {
                    if (this.canvas && this.canvas.id === 'bootCanvas') {
                        window.__bootCanvasTexts.push(String(text));
                    } else if (this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__hudCanvasTexts.push(String(text));
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1800)
            boot_texts = page.evaluate("Array.from(new Set(window.__bootCanvasTexts))")
            self.assertIn("BAND A · LTE 700-2690 MHz", boot_texts)
            for txt in boot_texts:
                if "LTE PCI" in txt:
                    self.assertNotIn(" 2G", txt)
                    self.assertNotIn(" 5G", txt)

            # Enter HUD view and verify HUD_PEAKS + HUD canvas texts
            page.click("#enterB")
            page.wait_for_timeout(900)
            hud_info = page.evaluate(
                """
                (function() {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var ltePeaks = (window.HUD_PEAKS || []).filter(function(p) {
                        return p.c && p.c.type === 'LTE CELL';
                    }).map(function(p) {
                        return {id: p.c.id, mhz: p.c.mhz, bn: p.bn};
                    });
                    return {
                        texts: Array.from(new Set(window.__hudCanvasTexts || [])),
                        ltePeaks: ltePeaks
                    };
                })()
                """
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertIn("BAND A · LTE 700-2690 MHz", hud_info["texts"])
            self.assertEqual(len(hud_info["ltePeaks"]), 2)
            for pk in hud_info["ltePeaks"]:
                self.assertGreaterEqual(pk["bn"], 2)
                self.assertLessEqual(pk["bn"], 28)
            for txt in hud_info["texts"]:
                if txt.startswith("PCI "):
                    self.assertNotIn(" 2G", txt)
                    self.assertNotIn(" 5G", txt)
        finally:
            ctx.close()

    def test_hud_scope_lock_suffixes_drawk_focus_and_clamped_leader_stems(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        now_ts = int(time.time())
        field_data = _make_field_payload()
        # Two long duplicate Wi-Fi SSIDs (2.4G + 5G) and two LTE cells near left edge to force clamped flipL
        field_data["wifi"] = [
            {
                "bssid": "aa:11:22:33:44:01",
                "ssid": "CORPORATE-OFFICE-WIFI",
                "rssi": -42,
                "mhz": 2437,
                "chan": 6,
                "sec": "WPA2",
                "first": now_ts - 60,
                "last": now_ts,
            },
            {
                "bssid": "aa:11:22:33:44:02",
                "ssid": "CORPORATE-OFFICE-WIFI",
                "rssi": -44,
                "mhz": 5180,
                "chan": 36,
                "sec": "WPA2",
                "first": now_ts - 60,
                "last": now_ts,
            },
        ]
        field_data["cells"] = [
            {
                "pci": 401,
                "earfcn": 5110,
                "band": "B12",
                "rsrp": -46,
                "freq": "B12 737.5/707.5 MHz",
                "mhz": 737.5,
                "first": now_ts - 60,
                "last": now_ts,
            },
            {
                "pci": 401,
                "earfcn": 3100,
                "band": "B7",
                "rsrp": -48,
                "freq": "B7 2655.0/2590.0 MHz",
                "mhz": 2655.0,
                "first": now_ts - 60,
                "last": now_ts,
            },
        ]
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
                    {"pci": 401, "earfcn": 5110, "rsrp": -46, "t": now_ts},
                    {"pci": 401, "earfcn": 3100, "rsrp": -48, "t": now_ts},
                ],
            },
            "watchdog": {},
            "wifi": [
                {
                    "bssid": "aa:11:22:33:44:01",
                    "ssid": "CORPORATE-OFFICE-WIFI",
                    "rssi": -42,
                    "mhz": 2437,
                    "chan": 6,
                    "sec": "WPA2",
                    "first": now_ts - 60,
                    "last": now_ts,
                },
                {
                    "bssid": "aa:11:22:33:44:02",
                    "ssid": "CORPORATE-OFFICE-WIFI",
                    "rssi": -44,
                    "mhz": 5180,
                    "chan": 36,
                    "sec": "WPA2",
                    "first": now_ts - 60,
                    "last": now_ts,
                },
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
            elif "/api/meta" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"watch": ["w:aa:11:22:33:44:02"], "occ": {}, "presence_1h": 0}),
                )
            elif "/api/" in url:
                route.fulfill(status=200, content_type="application/json", body="{}")
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.add_init_script(
            """
            (function() {
                window.__scopeCapture = { texts: [], stems: [], boxes: [] };
                var origBeginPath = CanvasRenderingContext2D.prototype.beginPath;
                var origMoveTo = CanvasRenderingContext2D.prototype.moveTo;
                var origLineTo = CanvasRenderingContext2D.prototype.lineTo;
                var origStroke = CanvasRenderingContext2D.prototype.stroke;
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                var origFillText = CanvasRenderingContext2D.prototype.fillText;

                CanvasRenderingContext2D.prototype.beginPath = function() {
                    if (this.canvas && this.canvas.id === 'hudScopeC') {
                        this.__curPath = [];
                    }
                    return origBeginPath.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.moveTo = function(x, y) {
                    if (this.canvas && this.canvas.id === 'hudScopeC' && this.__curPath) {
                        this.__curPath.push(['M', x, y]);
                    }
                    return origMoveTo.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.lineTo = function(x, y) {
                    if (this.canvas && this.canvas.id === 'hudScopeC' && this.__curPath) {
                        this.__curPath.push(['L', x, y]);
                    }
                    return origLineTo.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.stroke = function() {
                    if (this.canvas && this.canvas.id === 'hudScopeC' && this.__curPath && this.__curPath.length >= 2) {
                        var p0 = this.__curPath[0];
                        var pLast = this.__curPath[this.__curPath.length - 1];
                        if (p0[0] === 'M' && p0[2] >= 60 && (pLast[2] === 44 || pLast[2] === 58)) {
                            window.__scopeCapture.stems.push({
                                strokeStyle: String(this.strokeStyle),
                                pts: this.__curPath.slice()
                            });
                        }
                    }
                    return origStroke.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    if (this.canvas && this.canvas.id === 'hudScopeC' && y === 30 && h === 28 && (w === 136 || w === 160)) {
                        window.__scopeCapture.boxes.push({ x: x, y: y, w: w, h: h, fillStyle: String(this.fillStyle) });
                    }
                    return origFillRect.apply(this, arguments);
                };
                CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
                    if (this.canvas && this.canvas.id === 'hudScopeC' && y === 42) {
                        window.__scopeCapture.texts.push(String(text));
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(800)
            page.click("#enterB")
            page.wait_for_timeout(900)

            res = page.evaluate(
                """
                (function() {
                    function runOnce() {
                        window.__scopeCapture = { texts: [], stems: [], boxes: [] };
                        hudScopeLoop();
                        return {
                            texts: window.__scopeCapture.texts.slice(),
                            stems: window.__scopeCapture.stems.slice(),
                            boxes: window.__scopeCapture.boxes.slice(),
                            peaks: (window.HUD_PEAKS || []).map(function(p) {
                                return { skey: p.c.skey, id: p.c.id, hot: p.hot, x: p.x };
                            })
                        };
                    }

                    // 1. Duplicate long Wi-Fi 5G is watched (hot), 2.4G is non-hot
                    WATCH = { "w:aa:11:22:33:44:02": 1 };
                    HUD_HOVER = null;
                    DRAWK = null;
                    var dupWifi = runOnce();

                    // 2. DRAWK focuses an unwatched emitter without hover; closeDrawer clears it
                    WATCH = {};
                    HUD_HOVER = null;
                    DRAWK = "w:aa:11:22:33:44:01";
                    var withDrawk = runOnce();
                    closeDrawer();
                    var afterClose = runOnce();

                    // 3. Force a left-clamped flipL callout where p2.x falls inside [tx, tx + tw]
                    var origCons = HUD_CONS;
                    HUD_CONS = [
                        { id: "EDGE-BLOCKER", skey: "c:edge:1", type: "LTE CELL", mhz: SPEC_PROJ.binToMhz(12), freq: "B12 1465 MHz", sig: -40 },
                        { id: "CLAMP-LEFT-1", skey: "c:edge:2", type: "LTE CELL", mhz: SPEC_PROJ.binToMhz(8), freq: "B12 1159 MHz", sig: -42 }
                    ];
                    WATCH = {};
                    HUD_HOVER = null;
                    DRAWK = null;
                    var clamped = runOnce();
                    HUD_CONS = origCons;

                    return {
                        dupWifi: dupWifi,
                        withDrawk: withDrawk,
                        afterClose: afterClose,
                        clamped: clamped
                    };
                })()
                """
            )

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            # 1. Duplicate long Wi-Fi locked callout preserves 5G suffix
            self.assertIn("[LOCK] CORPORAT 5G", res["dupWifi"]["texts"])

            # 2. DRAWK highlights target without hover, and closeDrawer clears it
            drawk_peaks = {p["skey"]: p["hot"] for p in res["withDrawk"]["peaks"]}
            self.assertTrue(drawk_peaks.get("w:aa:11:22:33:44:01"))
            self.assertFalse(drawk_peaks.get("w:aa:11:22:33:44:02"))
            self.assertTrue(any(t.startswith("[LOCK] CORPORATE-O") for t in res["withDrawk"]["texts"]))

            closed_peaks = {p["skey"]: p["hot"] for p in res["afterClose"]["peaks"]}
            self.assertFalse(closed_peaks.get("w:aa:11:22:33:44:01"))
            self.assertFalse(any(t.startswith("[LOCK] ") for t in res["afterClose"]["texts"]))

            # 3. Every leader stem in clamped scenario connects cleanly without crossing its box
            stems = res["clamped"]["stems"]
            boxes = res["clamped"]["boxes"]
            self.assertEqual(len(stems), len(boxes))
            self.assertGreaterEqual(len(stems), 2)
            saw_bottom_edge_stem = False
            for stem, box in zip(stems, boxes):
                pts = stem["pts"]
                px = pts[0][1] - 0.5
                tx = box["x"]
                tw = box["w"]
                if px < tx:
                    self.assertEqual(len(pts), 3)
                    self.assertAlmostEqual(pts[2][1], tx, places=1)
                    self.assertEqual(pts[2][2], 44)
                elif px > tx + tw:
                    self.assertEqual(len(pts), 3)
                    self.assertAlmostEqual(pts[2][1], tx + tw, places=1)
                    self.assertEqual(pts[2][2], 44)
                else:
                    # Inside [tx, tx + tw]: straight vertical stem to bottom border (ty + 28 = 58)
                    saw_bottom_edge_stem = True
                    self.assertEqual(len(pts), 2)
                    self.assertAlmostEqual(pts[1][1], pts[0][1], places=1)
                    self.assertEqual(pts[1][2], 58)
            self.assertTrue(saw_bottom_edge_stem, f"Expected a clamped vertical stem to bottom edge, got: {stems} / {boxes}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
