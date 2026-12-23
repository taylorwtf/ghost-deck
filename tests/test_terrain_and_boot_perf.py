"""Regression tests for 8-slice terrain caps, Path2D fallback, and event-driven boot layout."""

import functools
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


def _extract_function_body(src, func_sig):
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
                return src[brace_start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {func_sig}")


class TestTerrainAndBootPerfStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_hud_and_boot_buffers_capped_at_eight_slices(self):
        self.assertIn("var HUD_BINS=120,HUD_SLICES=8,HUD_R=[]", self.html)
        self.assertIn("for(var _hr=0;_hr<HUD_SLICES;_hr++)", self.html)
        self.assertIn("while(HUD_R.length>HUD_SLICES)HUD_R.pop();", self.html)

        self.assertIn("var EMIT=[],BINS=120,HIST_SLICES=8,HIST_R=[]", self.html)
        self.assertIn("for(var hi=0;hi<HIST_SLICES;hi++)", self.html)
        self.assertIn("while(HIST_R.length>HIST_SLICES)HIST_R.pop();", self.html)

    def test_hoisted_tier_styles_and_path2d_fallback(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        tick_body = _extract_function_body(self.html, "function tick()")

        self.assertIn("var HUD_TIER_STROKE=[", self.html)
        self.assertNotIn("tierAl=", hud_body)
        self.assertIn("HUD_TIER_STROKE[", hud_body)
        self.assertIn("new Path2D(", hud_body)
        self.assertIn("HUD_RX[", hud_body)

        self.assertIn("var bTier=[", self.html)
        self.assertNotIn("var bTier=", tick_body)
        self.assertIn("new Path2D(", tick_body)
        self.assertIn("bootRX[", tick_body)

    def test_tick_has_no_layout_reads_and_stop_anim_removes_load_listener(self):
        tick_body = _extract_function_body(self.html, "function tick()")
        for forbidden in (
            "syncBootLayout",
            "clientWidth",
            "clientHeight",
            "getBoundingClientRect",
            "offsetTop",
            "offsetHeight",
        ):
            self.assertNotIn(
                forbidden,
                tick_body,
                f"Boot tick() must not perform per-frame layout read/sync: {forbidden}",
            )

        stop_anim_body = _extract_function_body(self.html, "function stopAnim()")
        self.assertIn('window.removeEventListener("load",onBootLoad)', stop_anim_body)
        self.assertIn('window.addEventListener("load",onBootLoad)', self.html)
        self.assertIn("document.fonts.ready", self.html)

    def test_modified_renderers_remain_strict_es5(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        tick_body = _extract_function_body(self.html, "function tick()")
        sync_body = _extract_function_body(self.html, "function syncBootLayout()")
        for name, body in (("hudScopeLoop", hud_body), ("tick", tick_body), ("syncBootLayout", sync_body)):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")
        self.assertIn("SPEC_PROJ.terrainBaseFar(", hud_body)
        self.assertIn("SPEC_PROJ.terrainSlice(", hud_body)
        self.assertIn("SPEC_PROJ.terrainBaseFar(", sync_body)
        self.assertIn("SPEC_PROJ.terrainSlice(", tick_body)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestTerrainAndBootPerfBrowser(unittest.TestCase):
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

    def _new_instrumented_page(self, disable_path2d=False, viewport=None):
        vp = viewport or {"width": 1920, "height": 1200}
        ctx = self.browser.new_context(viewport=vp)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        if disable_path2d:
            page.add_init_script("window.Path2D = undefined;")

        page.add_init_script(
            """
            (function() {
                window.__regStats = {
                    bootRec: false,
                    hudRec: false,
                    layoutReads: {
                        clientWidth: 0,
                        clientHeight: 0,
                        getBoundingClientRect: 0,
                        offsetTop: 0,
                        offsetHeight: 0
                    },
                    bootFills: [],
                    hudFills: [],
                    curBootFills: 0,
                    curHudFills: 0
                };
                function wrapGetter(proto, prop) {
                    var desc = Object.getOwnPropertyDescriptor(proto, prop);
                    if (!desc || !desc.get) return;
                    Object.defineProperty(proto, prop, {
                        configurable: true,
                        enumerable: desc.enumerable,
                        get: function() {
                            if (window.__regStats.bootRec) {
                                window.__regStats.layoutReads[prop]++;
                            }
                            return desc.get.call(this);
                        }
                    });
                }
                wrapGetter(Element.prototype, 'clientWidth');
                wrapGetter(Element.prototype, 'clientHeight');
                wrapGetter(HTMLElement.prototype, 'offsetTop');
                wrapGetter(HTMLElement.prototype, 'offsetHeight');
                var origBCR = Element.prototype.getBoundingClientRect;
                Element.prototype.getBoundingClientRect = function() {
                    if (window.__regStats.bootRec) {
                        window.__regStats.layoutReads.getBoundingClientRect++;
                    }
                    return origBCR.call(this);
                };
                var origFill = CanvasRenderingContext2D.prototype.fill;
                CanvasRenderingContext2D.prototype.fill = function() {
                    var id = this.canvas && this.canvas.id;
                    if (window.__regStats.bootRec && id === 'bootCanvas') {
                        window.__regStats.curBootFills++;
                    }
                    if (window.__regStats.hudRec && id === 'hudScopeC' && this.fillStyle === '#000000') {
                        window.__regStats.curHudFills++;
                    }
                    return origFill.apply(this, arguments);
                };
                var origRAF = window.requestAnimationFrame;
                window.requestAnimationFrame = function(cb) {
                    return origRAF.call(window, function(ts) {
                        if (cb && cb.name === 'tick' && window.__regStats.bootRec) {
                            window.__regStats.curBootFills = 0;
                            cb(ts);
                            window.__regStats.bootFills.push(window.__regStats.curBootFills);
                            return;
                        }
                        if (cb && cb.name === 'hudScopeLoop' && window.__regStats.hudRec) {
                            window.__regStats.curHudFills = 0;
                            cb(ts);
                            window.__regStats.hudFills.push(window.__regStats.curHudFills);
                            return;
                        }
                        return cb(ts);
                    });
                };
            })();
            """
        )
        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        return ctx, page, errors

    def test_boot_terrain_eight_slices_and_zero_steady_state_layout_reads(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            # Wait past initial t=0.36s terrain ignition and initial layout events
            page.wait_for_timeout(700)
            page.evaluate("window.__regStats.bootRec = true;")
            page.wait_for_timeout(750)
            page.evaluate("window.__regStats.bootRec = false;")

            stats = page.evaluate(
                """() => ({
                    layoutReads: window.__regStats.layoutReads,
                    bootFills: window.__regStats.bootFills
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreaterEqual(
                len(stats["bootFills"]),
                10,
                "Expected at least 10 steady-state boot frames",
            )
            self.assertTrue(
                all(n == 8 for n in stats["bootFills"]),
                f"Expected exactly 8 boot terrain fills per frame, got {stats['bootFills']}",
            )
            for prop, count in stats["layoutReads"].items():
                self.assertEqual(
                    count,
                    0,
                    f"Expected 0 {prop} reads during steady-state boot frames, got {count}",
                )
        finally:
            ctx.close()

    def test_hud_terrain_eight_slices_after_100_frames_and_trim_guard(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            page.wait_for_timeout(300)
            page.locator("#enterB").click()
            page.wait_for_timeout(600)

            # Drive 105+ frames and record terrain fills
            page.evaluate("window.__regStats.hudRec = true;")
            page.evaluate(
                """() => {
                    for (var i = 0; i < 105; i++) {
                        window.__regStats.curHudFills = 0;
                        window.hudScopeLoop();
                        window.__regStats.hudFills.push(window.__regStats.curHudFills);
                    }
                }"""
            )
            page.evaluate("window.__regStats.hudRec = false;")

            res = page.evaluate(
                """() => {
                    var lenAfter105 = window.HUD_R.length;
                    // Push excess rows and verify the while-loop cap trims back to 8
                    for (var k = 0; k < 4; k++) {
                        window.HUD_R.push(new Array(120).fill(0));
                    }
                    for (var f = 0; f < 4; f++) {
                        window.hudScopeLoop();
                    }
                    return {
                        lenAfter105: lenAfter105,
                        lenAfterTrim: window.HUD_R.length,
                        hudFills: window.__regStats.hudFills
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["lenAfter105"], 8)
            self.assertEqual(res["lenAfterTrim"], 8)
            self.assertGreaterEqual(len(res["hudFills"]), 105)
            self.assertTrue(
                all(n == 8 for n in res["hudFills"]),
                f"Expected exactly 8 HUD terrain fills per frame, got min={min(res['hudFills'])} max={max(res['hudFills'])}",
            )
        finally:
            ctx.close()

    def test_path2d_fallback_renders_without_errors(self):
        ctx, page, errors = self._new_instrumented_page(disable_path2d=True)
        try:
            page.wait_for_timeout(700)
            page.evaluate("window.__regStats.bootRec = true;")
            page.wait_for_timeout(450)
            page.evaluate("window.__regStats.bootRec = false;")

            boot_fills = page.evaluate("window.__regStats.bootFills")
            self.assertGreaterEqual(len(boot_fills), 5)
            self.assertTrue(all(n == 8 for n in boot_fills))

            page.locator("#enterB").click()
            page.wait_for_timeout(600)
            page.evaluate("window.__regStats.hudRec = true;")
            page.wait_for_timeout(450)
            page.evaluate("window.__regStats.hudRec = false;")

            hud_info = page.evaluate(
                """() => ({
                    path2d: typeof window.Path2D,
                    hudRLen: window.HUD_R.length,
                    hudFills: window.__regStats.hudFills
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors in Path2D fallback: {errors}")
            self.assertEqual(hud_info["path2d"], "undefined")
            self.assertEqual(hud_info["hudRLen"], 8)
            self.assertGreaterEqual(len(hud_info["hudFills"]), 5)
            self.assertTrue(all(n == 8 for n in hud_info["hudFills"]))
        finally:
            ctx.close()

    def test_hud_scope_physics_frame_rate_parity(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            page.wait_for_timeout(300)
            page.locator("#enterB").click()
            page.wait_for_timeout(400)

            res = page.evaluate(
                """() => {
                    function runSim(fps, durationSec) {
                        var frames = Math.round(fps * durationSec);
                        var stepMs = (durationSec * 1000) / frames;
                        var origDateNow = Date.now;
                        var origCons = window.HUD_CONS;
                        var origUnshift = window.HUD_R.unshift;
                        var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                        var simNow = 1700000000000;
                        var ridgeShifts = 0;
                        var wfRows = 0;
                        var initPeak = 80.0;

                        try {
                            window.HUD_CONS = [];
                            window.HUD_LAST_TS = 0;
                            window.HUD_RIDGE_ACC = 0;
                            window.HUD_WF_TS = simNow;
                            for (var b = 0; b < window.HUD_BINS; b++) {
                                window.HUD_PK[b] = initPeak;
                            }

                            Date.now = function() { return simNow; };
                            // Prime first frame at t=0 so HUD_LAST_TS and HUD_WF are initialized
                            window.hudScopeLoop();
                            window.HUD_WF_TS = simNow;
                            for (var b2 = 0; b2 < window.HUD_BINS; b2++) {
                                window.HUD_PK[b2] = initPeak;
                            }

                            var initialSlices = window.HUD_R.slice();
                            var wfCanvas = window.HUD_WF;

                            window.HUD_R.unshift = function() {
                                ridgeShifts++;
                                return origUnshift.apply(this, arguments);
                            };
                            CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                                if (this.canvas === wfCanvas && x === 0 && y === 0 && w === wfCanvas.width && this.fillStyle === '#000000') {
                                    wfRows += h;
                                }
                                return origFillRect.apply(this, arguments);
                            };

                            for (var f = 1; f <= frames; f++) {
                                simNow = 1700000000000 + f * stepMs;
                                window.hudScopeLoop();
                            }

                            var allRecycled = window.HUD_R.length === window.HUD_SLICES && window.HUD_R.every(function(sl) {
                                return (sl instanceof Float32Array) && initialSlices.indexOf(sl) !== -1;
                            });

                            return {
                                pkDecay: initPeak - window.HUD_PK[0],
                                ridgeShifts: ridgeShifts,
                                wfRows: wfRows,
                                hudRLen: window.HUD_R.length,
                                allRecycled: allRecycled,
                                curIsTyped: window.HUD_CUR instanceof Float32Array
                            };
                        } finally {
                            window.HUD_R.unshift = origUnshift;
                            CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                            Date.now = origDateNow;
                            window.HUD_CONS = origCons;
                        }
                    }

                    var r60 = runSim(60, 2.0);
                    var r20 = runSim(20, 2.0);

                    // Verify leaving HUD resets timing accumulators cleanly
                    var origView = window.VIEW;
                    window.HUD_LAST_TS = 123456;
                    window.HUD_RIDGE_ACC = 42;
                    window.VIEW = "map";
                    window.hudScopeLoop();
                    var resetState = {
                        lastTs: window.HUD_LAST_TS,
                        ridgeAcc: window.HUD_RIDGE_ACC
                    };
                    window.VIEW = origView;

                    return { r60: r60, r20: r20, resetState: resetState };
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            for label, r in (("60fps", res["r60"]), ("20fps", res["r20"])):
                self.assertAlmostEqual(
                    r["pkDecay"],
                    9.60,
                    delta=0.05,
                    msg=f"{label} peak decay expected ~9.60, got {r['pkDecay']}",
                )
                self.assertTrue(
                    29 <= r["ridgeShifts"] <= 30,
                    f"{label} ridge shifts expected 30 (+/-1), got {r['ridgeShifts']}",
                )
                self.assertEqual(
                    r["wfRows"],
                    13,
                    f"{label} waterfall rows expected 13, got {r['wfRows']}",
                )
                self.assertEqual(r["hudRLen"], 8)
                self.assertTrue(r["allRecycled"], f"{label} expected pre-allocated Float32Array slices to be recycled")
                self.assertTrue(r["curIsTyped"], f"{label} expected HUD_CUR to be Float32Array")

            self.assertAlmostEqual(
                res["r60"]["pkDecay"],
                res["r20"]["pkDecay"],
                delta=0.05,
                msg=f"60fps vs 20fps peak decay mismatch: {res['r60']['pkDecay']} vs {res['r20']['pkDecay']}",
            )
            self.assertLessEqual(
                abs(res["r60"]["ridgeShifts"] - res["r20"]["ridgeShifts"]),
                1,
                f"60fps vs 20fps ridge shift mismatch: {res['r60']['ridgeShifts']} vs {res['r20']['ridgeShifts']}",
            )
            self.assertEqual(res["resetState"]["lastTs"], 0)
            self.assertEqual(res["resetState"]["ridgeAcc"], 0)
        finally:
            ctx.close()

    def test_hud_terrain_depth_envelope_no_overshoot_or_clipping(self):
        cases = [
            (1920, 1200, False),
            (1024, 768, False),
            (1920, 1200, True),
            (1024, 768, True),
        ]
        for vw, vh, disable_path2d in cases:
            with self.subTest(viewport=f"{vw}x{vh}", path2d=not disable_path2d):
                ctx, page, errors = self._new_instrumented_page(
                    disable_path2d=disable_path2d,
                    viewport={"width": vw, "height": vh},
                )
                try:
                    page.wait_for_timeout(300)
                    page.locator("#enterB").click()
                    page.wait_for_timeout(550)

                    res = page.evaluate(
                        """() => {
                            var baseNear = 304, peakH = 236, topLine = baseNear - peakH;
                            var slices = [];
                            for (var ri = 0; ri < 8; ri++) {
                                var sl = window.SPEC_PROJ.terrainSlice(baseNear, peakH, ri / 7);
                                slices.push({ri: ri, baseFar: sl.baseFar, yBase: sl.yBase, scaleH: sl.scaleH});
                            }

                            var origCons = window.HUD_CONS;
                            var origRestore = CanvasRenderingContext2D.prototype.restore;
                            var snapshot = null;

                            try {
                                window.HUD_CONS = [
                                    {skey: "lte:1", id: "PCI 101", type: "LTE CELL", mhz: 1960, sig: -40},
                                    {skey: "wifi:1", id: "CORP-2G", type: "WIFI BSS", mhz: 2437, sig: -60},
                                    {skey: "wifi:2", id: "CORP-5G", type: "WIFI BSS", mhz: 5180, sig: -20},
                                    {skey: "wifi:3", id: "EDGE-5G", type: "WIFI BSS", mhz: 5745, sig: -75},
                                    {skey: "lte:2", id: "PCI 202", type: "LTE CELL", mhz: 734, sig: -90}
                                ];

                                // Populate all 8 historical slices, including full -10 dBm (amp=100) ridges on back slices
                                for (var s = 0; s < window.HUD_SLICES; s++) {
                                    var row = window.HUD_R[s];
                                    for (var b = 0; b < window.HUD_BINS; b++) {
                                        row[b] = 2.0;
                                    }
                                    var peakAmp = (s === 0) ? 90 : 100;
                                    var bins = [12, 48, 84, 104];
                                    for (var bi = 0; bi < bins.length; bi++) {
                                        var center = bins[bi];
                                        for (var dk = -4; dk <= 4; dk++) {
                                            var idx = center + dk;
                                            if (idx >= 0 && idx < window.HUD_BINS) {
                                                row[idx] = Math.max(row[idx], peakAmp * Math.exp(-(dk * dk) / 5.2));
                                            }
                                        }
                                    }
                                }

                                CanvasRenderingContext2D.prototype.restore = function() {
                                    if (!snapshot && this.canvas && this.canvas.id === 'hudScopeC') {
                                        var pL = 56, pW = 1818 - 18 - 56;
                                        var above = this.getImageData(pL, 28, pW, 40).data; // y = 28..67
                                        var clipTop = this.getImageData(pL, 28, pW, 1).data; // y = 28
                                        var body = this.getImageData(pL, 70, pW, 234).data; // y = 70..303
                                        function countCyan(buf) {
                                            var n = 0;
                                            for (var i = 0; i < buf.length; i += 4) {
                                                var r = buf[i], g = buf[i + 1], b = buf[i + 2], a = buf[i + 3];
                                                if (a > 0 && g >= 20 && b >= 20 && g > r + 10 && b > r + 10) n++;
                                            }
                                            return n;
                                        }
                                        snapshot = {
                                            cyanAboveNeg10: countCyan(above),
                                            cyanAtClipTop: countCyan(clipTop),
                                            cyanInPlotBody: countCyan(body)
                                        };
                                    }
                                    return origRestore.apply(this, arguments);
                                };

                                // Hold HUD_LAST_TS at Date.now() so the loop renders our seeded historical slices directly
                                window.HUD_LAST_TS = Date.now();
                                window.HUD_RIDGE_ACC = 0;
                                window.hudScopeLoop();
                            } finally {
                                CanvasRenderingContext2D.prototype.restore = origRestore;
                                window.HUD_CONS = origCons;
                            }

                            return {
                                topLine: topLine,
                                slices: slices,
                                snapshot: snapshot,
                                path2dType: typeof window.Path2D
                            };
                        }"""
                    )
                    self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
                    if disable_path2d:
                        self.assertEqual(res["path2dType"], "undefined")
                    self.assertIsNotNone(res["snapshot"], "Failed to capture HUD terrain snapshot")

                    top_line = res["topLine"]
                    self.assertEqual(top_line, 68)
                    self.assertEqual(res["slices"][0]["yBase"], 304)
                    self.assertEqual(res["slices"][0]["scaleH"], 236)
                    self.assertAlmostEqual(res["slices"][7]["yBase"], 197.8, delta=1.0)
                    for sl in res["slices"]:
                        self.assertGreaterEqual(
                            sl["yBase"] - sl["scaleH"],
                            top_line - 1e-9,
                            f"Slice {sl['ri']} overshoots -10 dBm line: {sl}",
                        )
                        if sl["ri"] > 0:
                            self.assertGreater(
                                sl["yBase"] - sl["scaleH"],
                                top_line,
                                f"Historical slice {sl['ri']} must stay strictly below -10 dBm line: {sl}",
                            )

                    self.assertEqual(
                        res["snapshot"]["cyanAboveNeg10"],
                        0,
                        f"Found cyan terrain pixels above -10 dBm (y=28..67): {res['snapshot']}",
                    )
                    self.assertEqual(
                        res["snapshot"]["cyanAtClipTop"],
                        0,
                        f"Found cyan terrain pixels touching clip top (y=28): {res['snapshot']}",
                    )
                    self.assertGreater(
                        res["snapshot"]["cyanInPlotBody"],
                        500,
                        f"Expected visible cyan terrain pixels in plot body (y=70..303): {res['snapshot']}",
                    )
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
