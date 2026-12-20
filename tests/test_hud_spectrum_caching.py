"""Static and Playwright regression tests for HUD spectrum caching and wall-clock physics."""

import functools
import json
import os
import re
import threading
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
    _install_api_stubs,
)
from tests.test_terrain_and_boot_perf import _extract_function_body


def _strip_js_strings_and_comments(src):
    pattern = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    )
    return pattern.sub(" ", src)


class TestHudSpectrumCachingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_precomputed_kernel_and_no_per_frame_sort_or_exp(self):
        self.assertIn("var HUD_GAUSS=[];", self.html)
        self.assertIn("HUD_BASE_BINS", self.html)
        self.assertIn("HUD_CON_MAP", self.html)
        self.assertIn("HUD_PEAK_DBM", self.html)

        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        self.assertNotIn("Math.exp(", hud_body)
        self.assertNotIn(".sort(", hud_body)
        self.assertNotIn("HUD_FRM%4", hud_body)
        self.assertIn("HUD_BASE_BINS", hud_body)
        self.assertIn("HUD_NS_SEED", hud_body)
        self.assertIn("4.8*", hud_body)
        self.assertIn("while(HUD_R.length>HUD_SLICES)HUD_R.pop();", hud_body)

    def test_draw_op_rig_uses_cached_state_and_wall_clock(self):
        rig_body = _extract_function_body(self.html, "function drawOpRig()")
        self.assertNotIn("for(var i=0;i<HUD_CONS.length", rig_body)
        self.assertNotIn("OP_STATE.frame%15", rig_body)
        self.assertNotIn("-0.015", rig_body)
        self.assertIn("HUD_PEAK_DBM", rig_body)
        self.assertIn("HUD_CON_MAP", rig_body)
        self.assertIn("0.9*dtS", rig_body)
        self.assertIn("250", rig_body)

    def test_modified_functions_are_strict_es5(self):
        for sig in (
            "function refreshHudPeakHot()",
            "function updateHudScope(cons)",
            "function hudScopeLoop()",
            "function drawOpRig()",
        ):
            body = _strip_js_strings_and_comments(_extract_function_body(self.html, sig))
            for pat, label in (
                (r"\blet\b", "ES6 let"),
                (r"\bconst\b", "ES6 const"),
                (r"=>", "ES6 arrow function"),
                (r"`", "ES6 template literal"),
                (r"\?\?", "ES2020 nullish coalescing"),
                (r"\?\.", "ES2020 optional chaining"),
            ):
                self.assertIsNone(
                    re.search(pat, body),
                    f"Found forbidden {label} in {sig}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudSpectrumCachingBrowser(unittest.TestCase):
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

    def _open_hud_page(self, meta_watch=None):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1200})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        watch_box = {"watch": list(meta_watch or [])}

        def handle_meta(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {"watch": watch_box["watch"], "occ": {}, "presence_1h": 3}
                ),
            )

        page.route("**/api/meta", handle_meta)
        page.goto(self.base_url, wait_until="load")
        page.evaluate(
            """() => {
                var b = document.getElementById('bootz');
                if (b) b.style.display = 'none';
                if (window.ws) { window.ws.onclose = null; try { window.ws.close(); } catch(e) {} }
                window.connect = function(){};
                window.poll = function(){};
                window.VIEW = 'hud';
            }"""
        )
        return ctx, page, errors, watch_box

    def test_hud_r_eight_slices_recycling_and_67ms_cadence(self):
        ctx, page, errors, _ = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origNow = Date.now;
                    var fakeNow = 1700000000000;
                    Date.now = function() { return fakeNow; };
                    try {
                        window.HUD_LAST_MS = 0;
                        window.HUD_HIST_ACC = 0;
                        window.updateHudScope([
                            {skey: 'w:11:22:33:44:55:01', id: 'ALPHA_AP', mhz: 2437, sig: -48},
                            {skey: 'w:11:22:33:44:55:02', id: 'BETA_5G', mhz: 5220, sig: -62}
                        ]);
                        var initLen = window.HUD_R.length;
                        var origRows = window.HUD_R.slice();
                        // First frame seeds HUD_LAST_MS (dtMs = 0), no rotation
                        window.hudScopeLoop();
                        var afterInitSameHead = (window.HUD_R[0] === origRows[0]);

                        // Advance 40ms (< 67ms): still no rotation
                        fakeNow += 40;
                        window.hudScopeLoop();
                        var after40SameHead = (window.HUD_R[0] === origRows[0]);

                        // Advance 30ms (total 70ms >= 67ms): rotates once, recycling tail row origRows[7]
                        fakeNow += 30;
                        window.hudScopeLoop();
                        var recycledTailToHead = (window.HUD_R[0] === origRows[7]);
                        var shiftedOldHead = (window.HUD_R[1] === origRows[0]);

                        // Advance 10 more slices and verify all 8 references remain the exact original set
                        for (var s = 0; s < 10; s++) {
                            fakeNow += 67;
                            window.hudScopeLoop();
                        }
                        var allRecycled = true;
                        for (var r = 0; r < window.HUD_R.length; r++) {
                            if (origRows.indexOf(window.HUD_R[r]) === -1) allRecycled = false;
                        }
                        return {
                            initLen: initLen,
                            finalLen: window.HUD_R.length,
                            afterInitSameHead: afterInitSameHead,
                            after40SameHead: after40SameHead,
                            recycledTailToHead: recycledTailToHead,
                            shiftedOldHead: shiftedOldHead,
                            allRecycled: allRecycled
                        };
                    } finally {
                        Date.now = origNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["initLen"], 8)
            self.assertEqual(res["finalLen"], 8)
            self.assertTrue(res["afterInitSameHead"])
            self.assertTrue(res["after40SameHead"])
            self.assertTrue(res["recycledTailToHead"])
            self.assertTrue(res["shiftedOldHead"])
            self.assertTrue(res["allRecycled"])
        finally:
            ctx.close()

    def test_hud_peaks_caching_noise_gating_and_watch_hover_updates(self):
        ctx, page, errors, watch_box = self._open_hud_page(
            meta_watch=["w:aa:bb:cc:dd:ee:02"]
        )
        try:
            res = page.evaluate(
                """() => {
                    var origNow = Date.now;
                    var origExp = Math.exp;
                    var origSin = Math.sin;
                    var fakeNow = 1700000000000;
                    var expCalls = 0, sinCalls = 0;
                    Date.now = function() { return fakeNow; };
                    try {
                        window.WATCH = {};
                        window.HUD_HOVER = null;
                        window.HUD_NS_SEED = -1;
                        window.HUD_LAST_MS = 0;
                        window.updateHudScope([
                            {skey: 'w:aa:bb:cc:dd:ee:01', id: 'WEAK_AP', mhz: 2412, sig: -78},
                            {skey: 'w:aa:bb:cc:dd:ee:02', id: 'STRONG_AP', mhz: 5180, sig: -45},
                            {skey: 'w:aa:bb:cc:dd:ee:03', id: 'NOREAD_AP', mhz: 2437, sig: null},
                            {skey: 'w:aa:bb:cc:dd:ee:04', id: 'FLOOR_AP', mhz: 2462, sig: -210}
                        ]);
                        var peaksRef = window.HUD_PEAKS;
                        var peakOrder = peaksRef.map(function(p) { return p.c.skey; });
                        var mapHasNoRead = !!window.HUD_CON_MAP['w:aa:bb:cc:dd:ee:03'];
                        var peakDbm = window.HUD_PEAK_DBM;

                        // Instrument Math.exp and Math.sin during hudScopeLoop
                        Math.exp = function() { expCalls++; return origExp.apply(Math, arguments); };
                        Math.sin = function() { sinCalls++; return origSin.apply(Math, arguments); };

                        // Frame 1 at fakeNow -> computes noise once (120 sin calls)
                        window.hudScopeLoop();
                        var sinAfter1 = sinCalls;
                        var sameRef1 = (window.HUD_PEAKS === peaksRef);

                        // Frame 2 +16ms (same 12 Hz nsSeed) -> 0 new sin calls!
                        fakeNow += 16;
                        window.hudScopeLoop();
                        var sinAfter2 = sinCalls;
                        var sameRef2 = (window.HUD_PEAKS === peaksRef);

                        // Frame 3 +100ms (new 12 Hz nsSeed) -> 120 new sin calls
                        fakeNow += 100;
                        window.hudScopeLoop();
                        var sinAfter3 = sinCalls;

                        Math.exp = origExp;
                        Math.sin = origSin;

                        // Hover over STRONG_AP via #hudScopeC onmousemove -> updates hot in place
                        var sc = document.getElementById('hudScopeC');
                        var r = sc.getBoundingClientRect();
                        var p0 = window.HUD_PEAKS[0];
                        var hotBeforeHover = p0.hot;
                        sc.onmousemove({clientX: r.left + p0.x * (r.width / 1818), clientY: r.top + 50});
                        var hotOnHover = p0.hot;
                        var sameRefOnHover = (window.HUD_PEAKS === peaksRef);
                        sc.onmouseleave();
                        var hotAfterLeave = p0.hot;

                        return {
                            peakOrder: peakOrder,
                            mapHasNoRead: mapHasNoRead,
                            peakDbm: peakDbm,
                            expCalls: expCalls,
                            sinAfter1: sinAfter1,
                            sinAfter2: sinAfter2,
                            sinAfter3: sinAfter3,
                            sameRef1: sameRef1,
                            sameRef2: sameRef2,
                            hotBeforeHover: hotBeforeHover,
                            hotOnHover: hotOnHover,
                            sameRefOnHover: sameRefOnHover,
                            hotAfterLeave: hotAfterLeave
                        };
                    } finally {
                        Date.now = origNow;
                        Math.exp = origExp;
                        Math.sin = origSin;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(
                res["peakOrder"],
                ["w:aa:bb:cc:dd:ee:02", "w:aa:bb:cc:dd:ee:01"],
            )
            self.assertTrue(res["mapHasNoRead"])
            self.assertEqual(res["peakDbm"], -45)
            self.assertEqual(res["expCalls"], 0)
            self.assertEqual(res["sinAfter1"], 120)
            self.assertEqual(res["sinAfter2"], 120)
            self.assertEqual(res["sinAfter3"], 240)
            self.assertTrue(res["sameRef1"])
            self.assertTrue(res["sameRef2"])
            self.assertFalse(res["hotBeforeHover"])
            self.assertTrue(res["hotOnHover"])
            self.assertTrue(res["sameRefOnHover"])
            self.assertFalse(res["hotAfterLeave"])

            # Verify fm() updates WATCH and refreshes hot in place on cached HUD_PEAKS
            page.evaluate("window.__peaksBeforeFm = window.HUD_PEAKS; window.fm();")
            page.wait_for_function("window.WATCH && window.WATCH['w:aa:bb:cc:dd:ee:02'] === 1")
            fm_res = page.evaluate(
                """() => ({
                    sameRef: window.HUD_PEAKS === window.__peaksBeforeFm,
                    hot0: window.HUD_PEAKS[0].hot,
                    hot1: window.HUD_PEAKS[1].hot
                })"""
            )
            self.assertTrue(fm_res["sameRef"])
            self.assertTrue(fm_res["hot0"])
            self.assertFalse(fm_res["hot1"])

            # Remove from watch and verify fm() clears hot in place
            watch_box["watch"] = []
            page.evaluate("window.fm();")
            page.wait_for_function("!window.WATCH || !window.WATCH['w:aa:bb:cc:dd:ee:02']")
            fm_clear = page.evaluate(
                """() => ({
                    sameRef: window.HUD_PEAKS === window.__peaksBeforeFm,
                    hot0: window.HUD_PEAKS[0].hot
                })"""
            )
            self.assertTrue(fm_clear["sameRef"])
            self.assertFalse(fm_clear["hot0"])
        finally:
            ctx.close()

    def test_wall_clock_peak_decay_and_250ms_clamp(self):
        ctx, page, errors, _ = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origNow = Date.now;
                    var fakeNow = 1700000000000;
                    Date.now = function() { return fakeNow; };
                    try {
                        window.HUD_LAST_MS = 0;
                        window.HUD_HIST_ACC = 0;
                        window.updateHudScope([
                            {skey: 'w:aa:bb:cc:dd:ee:99', id: 'PEAK_AP', mhz: 2437, sig: -40}
                        ]);
                        var bn = window.HUD_PEAKS[0].bn;
                        // Populate HUD_PK[bn] to 70 (-40 + 110)
                        window.hudScopeLoop();
                        var peakInit = window.HUD_PK[bn];

                        // Clear contacts so peak decays toward noise floor
                        window.updateHudScope([]);

                        // Advance 100ms -> decay = 4.8 * 0.1 = 0.48
                        fakeNow += 100;
                        window.hudScopeLoop();
                        var peakAfter100 = window.HUD_PK[bn];

                        // Jump 5000ms (tab switch) -> clamped to 250ms -> decay = 4.8 * 0.25 = 1.2
                        fakeNow += 5000;
                        window.hudScopeLoop();
                        var peakAfterJump = window.HUD_PK[bn];

                        return {
                            peakInit: peakInit,
                            peakAfter100: peakAfter100,
                            peakAfterJump: peakAfterJump
                        };
                    } finally {
                        Date.now = origNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertAlmostEqual(res["peakInit"], 70.0, places=3)
            self.assertAlmostEqual(res["peakInit"] - res["peakAfter100"], 0.48, places=3)
            self.assertAlmostEqual(res["peakAfter100"] - res["peakAfterJump"], 1.2, places=3)
        finally:
            ctx.close()

    def test_draw_op_rig_dom_readouts_edge_cases_and_screenshot(self):
        ctx, page, errors, _ = self._open_hud_page()
        try:
            # 1. Populated contacts -> #opPeak, #opFocus, #opState
            page.evaluate(
                """() => {
                    window.WATCH = {'w:aa:bb:cc:dd:ee:01': 1};
                    window.HUD_HOVER = null;
                    window.DRAWK = null;
                    window.DW = null;
                    window.updateHudScope([
                        {skey: 'w:aa:bb:cc:dd:ee:01', id: 'CORP_5G', mhz: 5220, sig: -48},
                        {skey: 'w:aa:bb:cc:dd:ee:02', id: 'NOREAD_NODE', mhz: 2437, sig: null},
                        {skey: 'c:104', id: 'LTE_PCI104', mhz: 1950, sig: -74}
                    ]);
                }"""
            )
            page.wait_for_function("document.getElementById('opPeak').textContent === '-48 dBm'")
            normal = page.evaluate(
                """() => ({
                    peak: document.getElementById('opPeak').textContent,
                    focus: document.getElementById('opFocus').textContent,
                    state: document.getElementById('opState').textContent
                })"""
            )
            self.assertEqual(normal["peak"], "-48 dBm")
            self.assertEqual(normal["focus"], "WIDEBAND SCAN")
            self.assertEqual(normal["state"], "TRACKING 3")

            # Optional visual verification screenshot
            shot_path = os.environ.get("CAPTURE_HUD_SPECTRUM_SCREENSHOT")
            if shot_path:
                page.wait_for_timeout(300)
                page.screenshot(path=shot_path)

            # 2. Hover a NO READ contact -> HUD_CON_MAP resolves #opFocus & TARGET LOCK
            page.evaluate("window.HUD_HOVER = 'w:aa:bb:cc:dd:ee:02'; window.refreshHudPeakHot();")
            page.wait_for_function("document.getElementById('opFocus').textContent === 'NOREAD_NODE'")
            hover_st = page.evaluate("document.getElementById('opState').textContent")
            self.assertEqual(hover_st, "TARGET LOCK")

            # 3. DRAWK drawer override takes precedence over HUD_HOVER
            page.evaluate(
                """() => {
                    window.DRAWK = 'w:aa:bb:cc:dd:ee:01';
                    window.DW = {facts: {ssid: 'DRAWER_TARGET'}};
                }"""
            )
            page.wait_for_function("document.getElementById('opFocus').textContent === 'DRAWER_TARGET'")

            # 4. _opPulse triggers ANOMALY LOCK and decays over wall-clock time
            page.evaluate("window.DRAWK = null; window.DW = null; window.HUD_HOVER = null; window._opPulse(1.0);")
            page.wait_for_function("document.getElementById('opState').textContent === 'ANOMALY LOCK'")

            # 5. Empty HUD_CONS and null/<= -200 contacts fall back to WIDEBAND SCAN and -- dBm
            page.evaluate(
                """() => {
                    window.updateHudScope([
                        {skey: 'w:00:00:00:00:00:01', id: 'GHOST', mhz: 2412, sig: null},
                        {skey: 'w:00:00:00:00:00:02', id: 'DEEP_FLOOR', mhz: 2437, sig: -220}
                    ]);
                }"""
            )
            page.wait_for_function("document.getElementById('opPeak').textContent === '-- dBm'")
            null_focus = page.evaluate("document.getElementById('opFocus').textContent")
            self.assertEqual(null_focus, "WIDEBAND SCAN")

            page.evaluate("window.updateHudScope([]);")
            # Wait for alertPulse (1.0 decaying at 0.9/s -> ~1.1s) to drop below 0.15 and reach STANDBY
            page.wait_for_function(
                "document.getElementById('opState').textContent === 'STANDBY'",
                timeout=3500,
            )
            empty_res = page.evaluate(
                """() => ({
                    peak: document.getElementById('opPeak').textContent,
                    focus: document.getElementById('opFocus').textContent,
                    state: document.getElementById('opState').textContent,
                    scopeMeta: document.getElementById('scopeMeta').textContent
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(empty_res["peak"], "-- dBm")
            self.assertEqual(empty_res["focus"], "WIDEBAND SCAN")
            self.assertEqual(empty_res["state"], "STANDBY")
            self.assertIn("FLOOR", empty_res["scopeMeta"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
