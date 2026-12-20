"""Regression tests for unified HUD scope frequency math, waterfall draw order,
and immediate contact state synchronization in updateHudScope.
"""

import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
import time
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _extract_function_body(src, func_sig):
    start = src.find(func_sig)
    if start == -1:
        raise AssertionError(f"Could not find {func_sig!r}")
    brace_start = src.find("{", start)
    depth = 0
    for idx in range(brace_start, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[brace_start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig!r}")


def _install_minimal_api_stubs(page):
    now = time.time()
    payload = {
        "ts": now,
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "sdcard": "OK",
            "wifi_networks": 2,
            "lte_cells": [
                {"pci": 77, "earfcn": 2000, "rsrp": -78, "t": now, "src": "diag"},
            ],
        },
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "ALPHA_2G",
                "chan": 6,
                "mhz": 2437,
                "rssi": -52,
                "cipher": "WPA2",
                "first": now - 120,
                "last": now - 2,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "BRAVO_5G",
                "chan": 165,
                "mhz": 5825,
                "rssi": -64,
                "cipher": "WPA2",
                "first": now - 90,
                "last": now - 3,
            },
        ],
        "ble": [],
        "alerts": [],
        "ring": [],
        "watch": [],
        "notes": {},
        "acks": {},
    }

    def handle_route(route):
        url = route.request.url
        if "/api/all" in url or "/api/stage2" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            )
            return
        if "/api/hists" in url:
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        if "/api/insights" in url:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"items": []}),
            )
            return
        if "/api/" in url:
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        route.continue_()

    page.route("**/api/**", handle_route)


class TestHudScopeAccuracyStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_dead_code_removed_and_shared_helpers_present(self):
        self.assertNotIn("function scopeX(", self.html)
        self.assertNotIn("function mapBin(", self.html)
        self.assertIn("var HUD_BANDS=[", self.html)
        self.assertIn("function hudMapBin(", self.html)
        self.assertIn("function hudBinToMhz(", self.html)
        self.assertIn("function hudBuildPeaks(", self.html)

    def test_cursor_readout_and_axis_labels_unified(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        tick_body = _extract_function_body(self.html, "function tick()")
        self.assertIn("hudBinToMhz(sBin)", hud_body)
        self.assertIn("hudBinToMhz(sBin)", tick_body)
        self.assertNotIn("sBin<30?", hud_body)
        self.assertNotIn("sBin<30?", tick_body)
        self.assertIn("BAND A · LTE 700-2700 MHz", hud_body)
        self.assertIn("BAND A · LTE 700-2700 MHz", tick_body)
        self.assertNotIn("700-2600", hud_body)
        self.assertNotIn("700-2600", tick_body)

    def test_hud_scope_helpers_remain_strict_es5(self):
        funcs = [
            "function updateHudScope(",
            "function hudMapBin(",
            "function hudBinToMhz(",
            "function hudBuildPeaks(",
            "function hudScopeLoop()",
        ]
        forbidden = [
            (r"\b(?:let|const)\s+", "ES6 let/const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES8 async"),
            (r"\bawait\s+", "ES8 await"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\?\.", "ES2020 optional chaining"),
        ]
        for sig in funcs:
            body = _extract_function_body(self.html, sig)
            for pat, label in forbidden:
                self.assertIsNone(
                    re.search(pat, body),
                    f"Found forbidden {label} in {sig}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeAccuracyBrowser(unittest.TestCase):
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

    def _open_hud_page(self):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1080})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_minimal_api_stubs(page)
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_function("typeof window.hudMapBin === 'function'")
        # Dismiss boot overlay if present so HUD view is active
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof setView === 'function') setView('hud');
            }"""
        )
        return ctx, page, errors

    def test_frequency_round_trip_lte_b7_and_clamping(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var samples = [
                        // Band A: 700..2700 MHz (26 bins => half-bin step 38.47 MHz)
                        {mhz: 700, band: 'A', maxErr: 38.5},
                        {mhz: 729, band: 'A', maxErr: 38.5},
                        {mhz: 869, band: 'A', maxErr: 38.5},
                        {mhz: 1710, band: 'A', maxErr: 38.5},
                        {mhz: 1805, band: 'A', maxErr: 38.5},
                        {mhz: 1930, band: 'A', maxErr: 38.5},
                        {mhz: 2110, band: 'A', maxErr: 38.5},
                        {mhz: 2620, band: 'A', maxErr: 38.5},
                        {mhz: 2655, band: 'A', maxErr: 38.5},
                        {mhz: 2690, band: 'A', maxErr: 38.5},
                        {mhz: 2700, band: 'A', maxErr: 38.5},
                        // Band B: 2400..2485 MHz (36 bins => half-bin step 1.19 MHz)
                        {mhz: 2400, band: 'B', maxErr: 1.25},
                        {mhz: 2412, band: 'B', maxErr: 1.25},
                        {mhz: 2437, band: 'B', maxErr: 1.25},
                        {mhz: 2462, band: 'B', maxErr: 1.25},
                        {mhz: 2484, band: 'B', maxErr: 1.25},
                        {mhz: 2485, band: 'B', maxErr: 1.25},
                        // Band C: 5150..5885 MHz (44 bins => half-bin step 8.36 MHz)
                        {mhz: 5150, band: 'C', maxErr: 8.4},
                        {mhz: 5180, band: 'C', maxErr: 8.4},
                        {mhz: 5240, band: 'C', maxErr: 8.4},
                        {mhz: 5500, band: 'C', maxErr: 8.4},
                        {mhz: 5745, band: 'C', maxErr: 8.4},
                        {mhz: 5825, band: 'C', maxErr: 8.4},
                        {mhz: 5885, band: 'C', maxErr: 8.4}
                    ];
                    var roundTrip = samples.map(function(s) {
                        var bn = hudMapBin(s.mhz);
                        var back = hudBinToMhz(bn);
                        return {
                            mhz: s.mhz,
                            band: s.band,
                            bin: bn,
                            back: back,
                            err: Math.abs(back - s.mhz),
                            maxErr: s.maxErr
                        };
                    });

                    // LTE Band 7 from bandFreq(B7, 2000..2070) => 2620..2690 MHz
                    var b7Start = parseFloat(bandFreq('B7', 2000).dl);
                    var b7End = parseFloat(bandFreq('B7', 2700 - 2620 + 2000).dl);
                    var b7Bins = [hudMapBin(b7Start), hudMapBin(2655), hudMapBin(2690)];

                    // Edge clamping for frequencies and bins
                    var edgeFreqs = {
                        lowA: hudMapBin(500),
                        negA: hudMapBin(-100),
                        highA: hudMapBin(3500),
                        lowB: hudMapBin(2380),
                        highB: hudMapBin(2500),
                        lowC: hudMapBin(5000),
                        highC: hudMapBin(6500),
                        missing: hudMapBin(null),
                        undef: hudMapBin(undefined),
                        nanVal: hudMapBin(NaN)
                    };
                    var edgeBinInputs = [-50, -1, 0, 1, 2, 28, 29, 30, 31, 32, 68, 69, 70, 71, 72, 116, 119, 500, NaN, undefined, null];
                    var edgeBins = edgeBinInputs.map(function(b) {
                        var v = hudBinToMhz(b);
                        return {input: String(b), val: v, finite: isFinite(v), positive: v > 0};
                    });

                    return {
                        roundTrip: roundTrip,
                        b7Start: b7Start,
                        b7Bins: b7Bins,
                        edgeFreqs: edgeFreqs,
                        edgeBins: edgeBins
                    };
                }"""
            )
            for item in res["roundTrip"]:
                self.assertLessEqual(
                    item["err"],
                    item["maxErr"],
                    f"Round-trip error too high at {item['mhz']} MHz: bin={item['bin']} back={item['back']}",
                )
                if item["band"] == "A":
                    self.assertTrue(2 <= item["bin"] <= 28, f"Expected Band A bin for {item}")
                elif item["band"] == "B":
                    self.assertTrue(32 <= item["bin"] <= 68, f"Expected Band B bin for {item}")
                else:
                    self.assertTrue(72 <= item["bin"] <= 116, f"Expected Band C bin for {item}")

            self.assertAlmostEqual(res["b7Start"], 2620.0, places=1)
            for bn in res["b7Bins"]:
                self.assertTrue(2 <= bn <= 28, f"LTE Band 7 mapped outside Band A: bin={bn}")

            ef = res["edgeFreqs"]
            self.assertEqual(ef["lowA"], 2)
            self.assertEqual(ef["negA"], 2)
            self.assertEqual(ef["highA"], 28)
            self.assertEqual(ef["lowB"], 32)
            self.assertEqual(ef["highB"], 68)
            self.assertEqual(ef["lowC"], 72)
            self.assertEqual(ef["highC"], 116)
            self.assertTrue(32 <= ef["missing"] <= 68)
            self.assertTrue(32 <= ef["undef"] <= 68)
            self.assertTrue(32 <= ef["nanVal"] <= 68)

            for eb in res["edgeBins"]:
                self.assertTrue(eb["finite"], f"hudBinToMhz({eb['input']}) not finite: {eb['val']}")
                self.assertTrue(eb["positive"], f"hudBinToMhz({eb['input']}) not positive: {eb['val']}")
                self.assertGreaterEqual(eb["val"], 700.0)
                self.assertLessEqual(eb["val"], 5885.0)

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_waterfall_draw_priority_strong_and_watched_on_top(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    // Scenario 1: Two overlapping non-hot emitters on 2437 MHz (strong -30 dBm vs weak -92 dBm)
                    WATCH = {};
                    HUD_HOVER = null;
                    updateHudScope([
                        {skey: 'w:weak', id: 'WEAK_AP', mhz: 2437, sig: -92},
                        {skey: 'w:strong', id: 'STRONG_AP', mhz: 2437, sig: -30}
                    ]);
                    // Keep peaks sorted strongest-first for top-6 callout selection
                    var firstPeakSkey = HUD_PEAKS[0].c.skey;
                    var peakX = Math.round(HUD_PEAKS[0].x);
                    // Force a fresh waterfall step
                    HUD_WF = null;
                    hudScopeLoop();
                    HUD_WF_TS = Date.now() - 1000;
                    hudScopeLoop();
                    var wctx = HUD_WF.getContext('2d');
                    var cyanPx = Array.prototype.slice.call(wctx.getImageData(peakX, 0, 1, 1).data);

                    // Compare against weak-only baseline at same x
                    updateHudScope([
                        {skey: 'w:weak', id: 'WEAK_AP', mhz: 2437, sig: -92}
                    ]);
                    HUD_WF_TS = Date.now() - 1000;
                    hudScopeLoop();
                    var weakOnlyPx = Array.prototype.slice.call(wctx.getImageData(peakX, 0, 1, 1).data);

                    // Scenario 2: Weaker watched emitter (-85 dBm) overlapping stronger non-hot emitter (-30 dBm)
                    WATCH = {'w:watched': true};
                    HUD_HOVER = null;
                    updateHudScope([
                        {skey: 'w:strong', id: 'STRONG_AP', mhz: 2437, sig: -30},
                        {skey: 'w:watched', id: 'WATCHED_AP', mhz: 2437, sig: -85}
                    ]);
                    HUD_WF_TS = Date.now() - 1000;
                    hudScopeLoop();
                    var wx0 = Math.round(peakX - 8);
                    var leftBarPx = Array.prototype.slice.call(wctx.getImageData(wx0 + 2, 0, 1, 1).data);
                    var rightBarPx = Array.prototype.slice.call(wctx.getImageData(wx0 + 12, 0, 1, 1).data);

                    return {
                        firstPeakSkey: firstPeakSkey,
                        cyanPx: cyanPx,
                        weakOnlyPx: weakOnlyPx,
                        leftBarPx: leftBarPx,
                        rightBarPx: rightBarPx
                    };
                }"""
            )
            # Descending sort order preserved
            self.assertEqual(res["firstPeakSkey"], "w:strong")
            # Strong cyan (-30 dBm, alpha ~0.84 => G ~171, B ~177) must be much brighter than weak-only (-92 dBm, alpha ~0.22 => G ~45)
            self.assertGreater(
                res["cyanPx"][1],
                res["weakOnlyPx"][1] + 60,
                f"Expected strong cyan to paint over weak cyan: strong={res['cyanPx']} weak={res['weakOnlyPx']}",
            )
            # Watched magenta split-bar (rgb(226, 27, 121)) must paint on top of overlapping cyan bar
            self.assertGreater(
                res["leftBarPx"][0],
                80,
                f"Expected magenta red channel on left split-bar: {res['leftBarPx']}",
            )
            self.assertGreater(
                res["rightBarPx"][0],
                80,
                f"Expected magenta red channel on right split-bar: {res['rightBarPx']}",
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_update_hud_scope_sync_hover_cleanup_and_empty_reset(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    // Pause rAF so we verify synchronous updates BEFORE next hudScopeLoop frame
                    var origRaf = window.requestAnimationFrame;
                    window.requestAnimationFrame = function() { return 999999; };
                    HUD_RAF = 0;

                    try {
                        WATCH = {};
                        HUD_HOVER = null;
                        DRAWK = null;

                        var cA = {skey: 'w:aa:01', id: 'TARGET_A', mhz: 2412, sig: -48};
                        var cB = {skey: 'w:bb:02', id: 'TARGET_B', mhz: 5180, sig: -62};

                        // 1. Immediate HUD_PEAKS refresh before hudScopeLoop runs
                        updateHudScope([cA, cB]);
                        var syncPeaksLen = HUD_PEAKS.length;
                        var syncFirstKey = HUD_PEAKS[0] ? HUD_PEAKS[0].c.skey : null;

                        // 2. Simulate hovering TARGET_A with a highlighted contact row in #cb
                        var cb = document.getElementById('cb');
                        var row = document.createElement('div');
                        row.className = 'row hi';
                        row.setAttribute('data-k', 'w:aa:01');
                        cb.appendChild(row);
                        HUD_HOVER = 'w:aa:01';

                        // Track openDrawer calls when clicking canvas after contact removal
                        var drawerCalls = [];
                        var origOpenDrawer = window.openDrawer;
                        window.openDrawer = function(k) { drawerCalls.push(k); };

                        // Remove TARGET_A from contacts
                        updateHudScope([cB]);
                        var hoverAfterRemoval = HUD_HOVER;
                        var hiRowsAfterRemoval = document.querySelectorAll('#cb .row.hi').length;
                        var peaksAfterRemoval = HUD_PEAKS.map(function(p) { return p.c.skey; });

                        // Click scope canvas - must NOT trigger stale drawer open
                        var sc = document.getElementById('hudScopeC');
                        if (sc && sc.onclick) sc.onclick();
                        window.openDrawer = origOpenDrawer;

                        // 3. Populate HUD_PK and HUD_R with stale values, hover remaining contact, then empty HUD_CONS
                        HUD_HOVER = 'w:bb:02';
                        HUD_PK[10] = 88;
                        HUD_PK[50] = 72;
                        HUD_R[0][10] = 65;
                        HUD_R[HUD_R.length - 1][50] = 44;

                        updateHudScope([]);
                        var hoverAfterEmpty = HUD_HOVER;
                        var peaksAfterEmpty = HUD_PEAKS.length;
                        var maxPkAfterEmpty = 0;
                        for (var i = 0; i < HUD_PK.length; i++) {
                            if (HUD_PK[i] > maxPkAfterEmpty) maxPkAfterEmpty = HUD_PK[i];
                        }
                        var maxRAfterEmpty = 0;
                        for (var r = 0; r < HUD_R.length; r++) {
                            for (var b = 0; b < HUD_R[r].length; b++) {
                                if (HUD_R[r][b] > maxRAfterEmpty) maxRAfterEmpty = HUD_R[r][b];
                            }
                        }

                        // 4. Edge-case contacts: missing mhz, null sig, invalid sig
                        updateHudScope([
                            {skey: 'w:no_sig', id: 'NO_SIG', mhz: 2437, sig: null},
                            {skey: 'w:low_sig', id: 'LOW_SIG', mhz: 2437, sig: -250},
                            {skey: 'w:no_mhz', id: 'NO_MHZ', sig: -60}
                        ]);
                        var edgePeaks = HUD_PEAKS.map(function(p) {
                            return {skey: p.c.skey, bn: p.bn, xFinite: isFinite(p.x), yFinite: isFinite(p.y)};
                        });

                        return {
                            syncPeaksLen: syncPeaksLen,
                            syncFirstKey: syncFirstKey,
                            hoverAfterRemoval: hoverAfterRemoval,
                            hiRowsAfterRemoval: hiRowsAfterRemoval,
                            peaksAfterRemoval: peaksAfterRemoval,
                            drawerCalls: drawerCalls,
                            hoverAfterEmpty: hoverAfterEmpty,
                            peaksAfterEmpty: peaksAfterEmpty,
                            maxPkAfterEmpty: maxPkAfterEmpty,
                            maxRAfterEmpty: maxRAfterEmpty,
                            edgePeaks: edgePeaks
                        };
                    } finally {
                        window.requestAnimationFrame = origRaf;
                    }
                }"""
            )
            self.assertEqual(res["syncPeaksLen"], 2)
            self.assertEqual(res["syncFirstKey"], "w:aa:01")
            self.assertIsNone(res["hoverAfterRemoval"])
            self.assertEqual(res["hiRowsAfterRemoval"], 0)
            self.assertEqual(res["peaksAfterRemoval"], ["w:bb:02"])
            self.assertEqual(res["drawerCalls"], [])
            self.assertIsNone(res["hoverAfterEmpty"])
            self.assertEqual(res["peaksAfterEmpty"], 0)
            self.assertEqual(res["maxPkAfterEmpty"], 0)
            self.assertEqual(res["maxRAfterEmpty"], 0)
            self.assertEqual(len(res["edgePeaks"]), 1)
            self.assertEqual(res["edgePeaks"][0]["skey"], "w:no_mhz")
            self.assertTrue(res["edgePeaks"][0]["xFinite"])
            self.assertTrue(res["edgePeaks"][0]["yFinite"])
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
