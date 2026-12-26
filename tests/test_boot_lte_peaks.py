#!/usr/bin/env python3
"""Regression tests for deriving boot LTE peaks from measured RSRP and EARFCN."""

import functools
import json
import os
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

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _make_field_payload,
)
from tests.test_terrain_and_boot_perf import _extract_function_body


def _extract_function_full(src, func_sig):
    start = src.index(func_sig)
    brace_start = src.index("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


class TestBootLtePeaksStaticAndNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.load_boot_body = _extract_function_body(cls.html, "function loadBootData(d)")
        cls.load_boot_src = _extract_function_full(cls.html, "function loadBootData(d)")
        cls.is_valid_sig_src = _extract_function_full(cls.html, "function isValidSig(sig)")
        cls.band_of_src = _extract_function_full(cls.html, "function bandOf(e)")
        cls.band_freq_src = _extract_function_full(cls.html, "function bandFreq(band,e)")
        cls.spec_proj_src = _extract_function_full(cls.html, "var SPEC_PROJ=(function()") + ")();"
        cls.map_bin_src = _extract_function_full(cls.html, "function mapBin(mhz)")

    def test_load_boot_data_removes_hardcoded_lte_fallbacks(self):
        self.assertNotIn("mapBin(1950)", self.load_boot_body)
        self.assertNotIn("amp:68", self.load_boot_body)
        self.assertNotIn("||-82", self.load_boot_body)
        self.assertIn("bandOf(", self.load_boot_body)
        self.assertIn("bandFreq(", self.load_boot_body)

    def test_load_boot_data_remains_strict_es5(self):
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, self.load_boot_src),
                f"ES5 violation ({label}) found in loadBootData",
            )

    def _run_load_boot_data_in_node(self, payload_js):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        driver = (
            "var BINS = 120;\n"
            "var EMIT = [];\n"
            "var bootLoaded = true;\n"
            "function $(id) { return null; }\n"
            "function bar() {}\n"
            "function arm() {}\n"
            "function relayTick() {}\n"
            "function countUp() {}\n"
            + self.band_of_src
            + "\n"
            + self.band_freq_src
            + "\n"
            + self.spec_proj_src
            + "\n"
            + self.map_bin_src
            + "\n"
            + self.is_valid_sig_src
            + "\n"
            + self.load_boot_src
            + "\n"
            + f"var payload = {payload_js};\n"
            + "loadBootData(payload);\n"
            + "console.log(JSON.stringify({emit: EMIT, map1940: mapBin(1940.0), map1835: mapBin(1835.0), map2110: mapBin(2110.0)}));\n"
        )
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(proc.stdout.strip())

    def test_skips_simless_and_invalid_lte_cells(self):
        payload_js = """{
            state: {
                lte_cells: [
                    {pci: 101, earfcn: 700},
                    {pci: 102, earfcn: 700, rsrp: null},
                    {pci: 103, earfcn: 700, rsrp: "-75"},
                    {pci: 104, earfcn: 700, rsrp: NaN},
                    {pci: 105, earfcn: 700, rsrp: Infinity},
                    {pci: 106, earfcn: 700, rsrp: -Infinity},
                    {pci: 107, earfcn: 700, rsrp: 0},
                    {pci: 108, earfcn: 700, rsrp: -0},
                    {pci: 116, earfcn: 700, rsrp: -200},
                    {pci: 117, earfcn: 700, rsrp: -201},
                    {pci: 109, rsrp: -75},
                    {pci: 110, earfcn: null, rsrp: -75},
                    {pci: 111, earfcn: "", rsrp: -75},
                    {pci: 112, earfcn: false, rsrp: -75},
                    {pci: 113, earfcn: NaN, rsrp: -75},
                    {pci: 114, earfcn: 99999, rsrp: -75},
                    {pci: 115, earfcn: 2700, rsrp: -75},
                    null
                ]
            },
            wifi: [
                null,
                {ssid: "NULL-AP", rssi: null, mhz: 2437},
                {ssid: "ZERO-AP", rssi: 0, mhz: 2437},
                {ssid: "NEGZERO-AP", rssi: -0, mhz: 2437},
                {ssid: "EMPTY-AP", rssi: "", mhz: 2437},
                {ssid: "BOOL-AP", rssi: false, mhz: 2437},
                {ssid: "STR-AP", rssi: "-65", mhz: 2437},
                {ssid: "NAN-AP", rssi: NaN, mhz: 2437},
                {ssid: "INF-AP", rssi: Infinity, mhz: 2437},
                {ssid: "NINF-AP", rssi: -Infinity, mhz: 2437},
                {ssid: "FLOOR-AP", rssi: -200, mhz: 2437},
                {ssid: "BELOW-AP", rssi: -205, mhz: 2437}
            ]
        }"""
        res = self._run_load_boot_data_in_node(payload_js)
        self.assertEqual(res["emit"], [])

    def test_computes_exact_bin_amp_and_sig_for_measured_lte_cells(self):
        payload_js = """{
            state: {
                lte_cells: [
                    {pci: 201, earfcn: 700, rsrp: -72},
                    {pci: 202, earfcn: 1500, rsrp: -109},
                    {pci: 204, earfcn: 700, rsrp: -115},
                    {pci: 0, earfcn: 0, rsrp: 0},
                    {pci: 203, earfcn: 700}
                ]
            },
            wifi: [
                {ssid: "CORP-AP", rssi: -55, mhz: 2437},
                {ssid: "WEAK-AP", rssi: -110, mhz: 5180},
                {ssid: "ZERO-AP", rssi: 0, mhz: 2412}
            ]
        }"""
        res = self._run_load_boot_data_in_node(payload_js)
        emit = res["emit"]
        self.assertEqual(len(emit), 5)

        # Sorted by sig descending: -55, -72, -109, -110, -115 (0 rejected)
        self.assertEqual(emit[0]["lbl"], "CORP-AP")
        self.assertEqual(emit[0]["sig"], -55)
        self.assertEqual(emit[0]["amp"], 55)
        self.assertEqual(
            emit[1],
            {"bin": res["map1940"], "amp": 38, "sig": -72, "lbl": "LTE PCI 201"},
        )
        self.assertEqual(
            emit[2],
            {"bin": res["map1835"], "amp": 4, "sig": -109, "lbl": "LTE PCI 202"},
        )
        self.assertEqual(emit[3]["lbl"], "WEAK-AP")
        self.assertEqual(emit[3]["sig"], -110)
        self.assertEqual(emit[3]["amp"], 4)
        self.assertEqual(
            emit[4],
            {"bin": res["map1940"], "amp": 4, "sig": -115, "lbl": "LTE PCI 204"},
        )

    def test_band_helpers_remain_strict_es5(self):
        combined = self.band_of_src + "\n" + self.band_freq_src
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
        ]:
            self.assertIsNone(
                re.search(pattern, combined),
                f"ES5 violation ({label}) found in bandOf/bandFreq",
            )

    def test_frontend_earfcn_lookup_matches_backend_and_3gpp_all_23_bands(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")

        from deck import deck_server, scout_ingest

        expected_duplex = {
            "B1": 190,
            "B2": 80,
            "B3": 95,
            "B4": 400,
            "B5": 45,
            "B7": 120,
            "B8": 45,
            "B12": 30,
            "B13": -31,
            "B14": -30,
            "B17": 30,
            "B20": -41,
            "B25": 80,
            "B26": 45,
            "B28": 55,
            "B30": 45,
            "B38": 0,
            "B41": 0,
            "B42": 0,
            "B43": 0,
            "B48": 0,
            "B66": 400,
            "B71": -46,
        }

        probe_cases = []
        for lo, hi, f_low, band in scout_ingest._LTE_EARFCN_BANDS:
            mid = (lo + hi) // 2
            for earfcn in (lo, mid, hi):
                probe_cases.append(
                    {
                        "earfcn": earfcn,
                        "band": band,
                        "dl": round(f_low + 0.1 * (earfcn - lo), 1),
                        "ul": round(f_low + 0.1 * (earfcn - lo) - expected_duplex[band], 1),
                    }
                )

        driver = (
            self.band_of_src
            + "\n"
            + self.band_freq_src
            + "\n"
            + self.spec_proj_src
            + "\n"
            + "var preInit = bandFreq('B71', 68586);\n"
            + f"var cases = {json.dumps(probe_cases)};\n"
            + "var results = [];\n"
            + "for (var i = 0; i < cases.length; i++) {\n"
            + "  var e = cases[i].earfcn;\n"
            + "  var b = bandOf(e);\n"
            + "  var f = bandFreq(b, e);\n"
            + "  results.push({earfcn: e, band: b, freq: f});\n"
            + "}\n"
            + "var invalid = {\n"
            + "  nullBand: bandOf(null),\n"
            + "  undefBand: bandOf(undefined),\n"
            + "  strBand: bandOf('700'),\n"
            + "  nanBand: bandOf(NaN),\n"
            + "  infBand: bandOf(Infinity),\n"
            + "  negBand: bandOf(-1),\n"
            + "  gapBand: bandOf(2700),\n"
            + "  mismatchFreq: bandFreq('B3', 2500),\n"
            + "  outOfRangeLow: bandFreq('B2', 599),\n"
            + "  outOfRangeHigh: bandFreq('B2', 1200),\n"
            + "  strFreq: bandFreq('B2', '700'),\n"
            + "  nanFreq: bandFreq('B2', NaN),\n"
            + "  unknownFreq: bandFreq('?', 700)\n"
            + "};\n"
            + "var clampBins = {\n"
            + "  b71: SPEC_PROJ.mapBin(parseFloat(bandFreq('B71', 68586).dl), 'lte'),\n"
            + "  b42: SPEC_PROJ.mapBin(parseFloat(bandFreq('B42', 42590).dl), 'lte'),\n"
            + "  b43: SPEC_PROJ.mapBin(parseFloat(bandFreq('B43', 44590).dl), 'lte'),\n"
            + "  b48: SPEC_PROJ.mapBin(parseFloat(bandFreq('B48', 55990).dl), 'lte')\n"
            + "};\n"
            + "console.log(JSON.stringify({preInit: preInit, results: results, invalid: invalid, clampBins: clampBins}));\n"
        )
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        out = json.loads(proc.stdout.strip())

        # Calling bandFreq before bandOf must lazily initialize bandOf._T
        self.assertEqual(out["preInit"], {"dl": "617.0", "ul": "663.0"})

        # All 23 bands (69 boundary + midpoint probes) must match 3GPP TS 36.101
        self.assertEqual(len(out["results"]), len(probe_cases))
        for expected, actual in zip(probe_cases, out["results"]):
            self.assertEqual(
                actual["band"],
                expected["band"],
                f"Band mismatch for EARFCN {expected['earfcn']}",
            )
            self.assertIsNotNone(actual["freq"])
            self.assertEqual(
                actual["freq"]["dl"],
                f"{expected['dl']:.1f}",
                f"DL mismatch for {expected['band']} EARFCN {expected['earfcn']}",
            )
            self.assertEqual(
                actual["freq"]["ul"],
                f"{expected['ul']:.1f}",
                f"UL mismatch for {expected['band']} EARFCN {expected['earfcn']}",
            )

        # Cross-check all 14 shared bands directly against deck_server.earfcn_mhz
        results_by_earfcn = {r["earfcn"]: r for r in out["results"]}
        for lo, hi, _f_low in deck_server._LTE_EARFCN_BANDS:
            for earfcn in (lo, (lo + hi) // 2, hi):
                backend_mhz = deck_server.earfcn_mhz(earfcn)
                self.assertIsNotNone(backend_mhz)
                self.assertIn(earfcn, results_by_earfcn)
                self.assertEqual(
                    float(results_by_earfcn[earfcn]["freq"]["dl"]),
                    backend_mhz,
                    f"Frontend/backend mismatch for EARFCN {earfcn}",
                )

        # Invalid, gap, non-numeric, and mismatched inputs must never compute frequencies
        inv = out["invalid"]
        for k in ("nullBand", "undefBand", "strBand", "nanBand", "infBand", "negBand", "gapBand"):
            self.assertEqual(inv[k], "?", f"Expected '?' for {k}")
        for k in ("mismatchFreq", "outOfRangeLow", "outOfRangeHigh", "strFreq", "nanFreq", "unknownFreq"):
            self.assertIsNone(inv[k], f"Expected null for {k}")

        # Band 71 and high TDD bands clamp cleanly into Band A padMin (2) / padMax (28)
        self.assertEqual(out["clampBins"]["b71"], 2)
        self.assertEqual(out["clampBins"]["b42"], 28)
        self.assertEqual(out["clampBins"]["b43"], 28)
        self.assertEqual(out["clampBins"]["b48"], 28)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestBootLtePeaksBrowser(unittest.TestCase):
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

    def _run_boot_canvas_capture(self, lte_cells, wifi_rows):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        field_data = _make_field_payload()
        stage2_data = {
            "state": {
                "wifi": "LIVE",
                "lte": "LIVE",
                "ble": "STANDBY",
                "gnss": "LIVE",
                "rtl_sdr": "STANDBY",
                "sdcard": "LIVE",
                "wifi_networks": len(wifi_rows),
                "lte_cells": lte_cells,
            },
            "watchdog": {},
            "wifi": wifi_rows,
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": len(lte_cells),
            "gnss_n": 1,
        }

        def handle_route(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(stage2_data),
                )
            elif "/api/field" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(field_data),
                )
            elif "/api/" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body="{}",
                )
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.add_init_script(
            """
            (function() {
                window.__bootCanvasTexts = [];
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text) {
                    if (this.canvas && this.canvas.id === 'bootCanvas') {
                        window.__bootCanvasTexts.push(String(text));
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1700)
            texts = page.evaluate("Array.from(new Set(window.__bootCanvasTexts))")
            return texts, errors
        finally:
            ctx.close()

    def test_simless_lte_draws_no_fabricated_callout(self):
        texts, errors = self._run_boot_canvas_capture(
            lte_cells=[{"pci": 301, "earfcn": 700}],
            wifi_rows=[],
        )
        self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        self.assertNotIn("LTE PCI 301", texts)
        self.assertNotIn("-82 dBm", texts)

    def test_measured_lte_draws_real_rsrp_callout(self):
        texts, errors = self._run_boot_canvas_capture(
            lte_cells=[
                {"pci": 401, "earfcn": 700, "rsrp": -68},
                {"pci": 402, "earfcn": 700},
            ],
            wifi_rows=[
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "CORP-AP-01",
                    "rssi": -48,
                    "mhz": 2437,
                    "last": int(time.time()),
                }
            ],
        )
        self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        self.assertIn("LTE PCI 401", texts)
        self.assertIn("-68 dBm", texts)
        self.assertNotIn("LTE PCI 402", texts)
        self.assertNotIn("-82 dBm", texts)

    def test_zero_rssi_and_rsrp_draw_no_zero_dbm_callout(self):
        texts, errors = self._run_boot_canvas_capture(
            lte_cells=[
                {"pci": 501, "earfcn": 700, "rsrp": 0},
                {"pci": 502, "earfcn": 700, "rsrp": -68},
            ],
            wifi_rows=[
                {
                    "bssid": "aa:bb:cc:dd:ee:05",
                    "ssid": "ZERO-AP-01",
                    "rssi": 0,
                    "mhz": 2437,
                    "last": int(time.time()),
                },
                {
                    "bssid": "aa:bb:cc:dd:ee:06",
                    "ssid": "REAL-AP-01",
                    "rssi": -54,
                    "mhz": 5180,
                    "last": int(time.time()),
                },
            ],
        )
        self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        self.assertNotIn("0 dBm", texts)
        self.assertNotIn("LTE PCI 501", texts)
        self.assertNotIn("ZERO-AP-01", texts)
        self.assertIn("LTE PCI 502", texts)
        self.assertIn("-68 dBm", texts)
        self.assertIn("REAL-AP-01", texts)
        self.assertIn("-54 dBm", texts)


if __name__ == "__main__":
    unittest.main()
