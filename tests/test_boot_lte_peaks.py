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
