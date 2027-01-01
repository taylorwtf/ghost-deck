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
        self.assertIn('typeof Path2D==="function"', hud_body)
        self.assertIn("HUD_RX[", hud_body)
        self.assertIn("HUD_BG", hud_body)
        self.assertIn("HUD_GRID_OVL", hud_body)
        self.assertIn("HUD_TERRAIN_FILLS", hud_body)
        self.assertIn("HUD_TERRAIN_STROKES", hud_body)
        self.assertNotIn("var HUD_TERRAIN=", self.html)
        self.assertNotIn("HUD_TERRAIN=", hud_body)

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
        for func_sig in (
            "function hudScopeLoop()",
            "function tick()",
            "function rebuildHudScopeCache(plottableFn)",
            "function syncHudPeakFlags()",
            "function ensureHudScopeCache(plottableFn)",
            "function rebuildBootCarrier()",
            "function drawOpRig(now)",
        ):
            body = _extract_function_body(self.html, func_sig)
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {func_sig}")
            self.assertNotIn("=>", body, f"Arrow function in {func_sig}")
            self.assertNotIn("`", body, f"Template literal in {func_sig}")

    def test_hud_cache_op_rig_lookup_and_boot_elapsed_physics(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        op_body = _extract_function_body(self.html, "function drawOpRig(now)")
        tick_body = _extract_function_body(self.html, "function tick()")

        self.assertIn("ensureHudScopeCache(", hud_body)
        self.assertIn("HUD_NOISE[", hud_body)
        self.assertIn("HUD_CARRIER[", hud_body)
        fast_path = hud_body.split("}else{", 1)[0]
        self.assertNotIn("Math.exp(", fast_path)
        self.assertNotIn("peaks.sort(", fast_path)

        self.assertIn("HUD_PEAK_DBM", op_body)
        self.assertIn("HUD_CON_MAP", op_body)
        self.assertNotIn("for(var i=0;i<HUD_CONS.length", op_body)

        self.assertIn("bootTarget[", tick_body)
        self.assertIn("bootNoise[", tick_body)
        self.assertIn("bootCarrier[", tick_body)
        self.assertIn("6.0*dt", tick_body)
        self.assertIn("BOOT_RIDGE_STEP_MS", tick_body)
        self.assertNotIn("binVal.slice()", tick_body)
        self.assertNotIn("frame%4===0", tick_body)
        tick_fast_path = tick_body.split("}else{", 1)[0]
        self.assertNotIn("Math.exp(", tick_fast_path)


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

    def _new_instrumented_page(self, disable_path2d=False):
        ctx = self.browser.new_context(viewport={"width": 1920, "height": 1200})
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
                    hudScopeFills: [],
                    hudPath2dAllocs: [],
                    curBootFills: 0,
                    curHudScopeFills: 0,
                    curHudPath2dAllocs: 0
                };
                if (typeof window.Path2D === 'function') {
                    var OrigPath2D = window.Path2D;
                    window.Path2D = function() {
                        if (window.__regStats.hudRec) {
                            window.__regStats.curHudPath2dAllocs++;
                        }
                        if (arguments.length === 0) return new OrigPath2D();
                        return new OrigPath2D(arguments[0]);
                    };
                    window.Path2D.prototype = OrigPath2D.prototype;
                }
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
                    if (window.__regStats.hudRec && this.fillStyle === '#000000' && id === 'hudScopeC') {
                        window.__regStats.curHudScopeFills++;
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
                            window.__regStats.curHudScopeFills = 0;
                            window.__regStats.curHudPath2dAllocs = 0;
                            cb(ts);
                            window.__regStats.hudScopeFills.push(window.__regStats.curHudScopeFills);
                            window.__regStats.hudPath2dAllocs.push(window.__regStats.curHudPath2dAllocs);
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

            # Drive 105 frames at simulated 60fps so both dirty 15 Hz frames and cached frames run
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var simNow = 1700000000000;
                    var stepMs = 1000 / 60;
                    try {
                        Date.now = function() { return simNow; };
                        performance.now = function() { return simNow; };
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        // Prime caches at t=0
                        window.hudScopeLoop();

                        window.__regStats.hudScopeFills = [];
                        window.__regStats.hudPath2dAllocs = [];
                        window.__regStats.hudRec = true;
                        for (var i = 1; i <= 105; i++) {
                            simNow = 1700000000000 + i * stepMs;
                            window.__regStats.curHudScopeFills = 0;
                            window.__regStats.curHudPath2dAllocs = 0;
                            window.hudScopeLoop();
                            window.__regStats.hudScopeFills.push(window.__regStats.curHudScopeFills);
                            window.__regStats.hudPath2dAllocs.push(window.__regStats.curHudPath2dAllocs);
                        }
                        window.__regStats.hudRec = false;

                        var lenAfter105 = window.HUD_R.length;
                        // Push excess rows and verify the while-loop cap trims back to 8
                        for (var k = 0; k < 4; k++) {
                            window.HUD_R.push(new Array(120).fill(0));
                        }
                        for (var f = 0; f < 4; f++) {
                            simNow += stepMs;
                            window.hudScopeLoop();
                        }
                        return {
                            lenAfter105: lenAfter105,
                            lenAfterTrim: window.HUD_R.length,
                            hudScopeFills: window.__regStats.hudScopeFills,
                            hudPath2dAllocs: window.__regStats.hudPath2dAllocs
                        };
                    } finally {
                        window.__regStats.hudRec = false;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["lenAfter105"], 8)
            self.assertEqual(res["lenAfterTrim"], 8)
            self.assertEqual(len(res["hudScopeFills"]), 105)
            self.assertTrue(
                all(n == 8 for n in res["hudScopeFills"]),
                f"Expected 8 direct terrain fills on #hudScopeC per frame, got {res['hudScopeFills']}",
            )
            self.assertTrue(
                all(n in (0, 16) for n in res["hudPath2dAllocs"]),
                f"Expected 16 Path2D allocs (8 fill + 8 stroke) on 15 Hz frames and 0 on cached frames, got {res['hudPath2dAllocs']}",
            )
            dirty_frames = sum(1 for n in res["hudPath2dAllocs"] if n == 16)
            cached_frames = sum(1 for n in res["hudPath2dAllocs"] if n == 0)
            self.assertTrue(
                24 <= dirty_frames <= 28,
                f"Expected ~26 dirty 15 Hz Path2D rebuild frames in 105 60fps frames, got {dirty_frames}",
            )
            self.assertTrue(
                77 <= cached_frames <= 81,
                f"Expected ~79 cached Path2D reuse frames in 105 60fps frames, got {cached_frames}",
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
                    hudScopeFills: window.__regStats.hudScopeFills
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors in Path2D fallback: {errors}")
            self.assertEqual(hud_info["path2d"], "undefined")
            self.assertEqual(hud_info["hudRLen"], 8)
            self.assertGreaterEqual(len(hud_info["hudScopeFills"]), 5)
            self.assertTrue(
                all(n == 8 for n in hud_info["hudScopeFills"]),
                f"Expected 8 direct fallback terrain fills on #hudScopeC, got {hud_info['hudScopeFills']}",
            )
        finally:
            ctx.close()

    def test_hud_offscreen_backdrop_and_terrain_cache_steady_state_and_invalidation(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            page.wait_for_timeout(300)
            page.locator("#enterB").click()
            page.wait_for_timeout(400)

            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origStroke = CanvasRenderingContext2D.prototype.stroke;
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                    var origFill = CanvasRenderingContext2D.prototype.fill;
                    var simNow = 1700000100000;
                    var counts = null;
                    var STATIC_LABELS = {
                        "-10": 1, "-35": 1, "-60": 1, "-85": 1, "-110": 1,
                        "BAND A · LTE 700-2690 MHz": 1, "LTE 700-2690": 1,
                        "BAND B · ISM 2.40-2.48 GHz": 1, "ISM 2.4G": 1,
                        "BAND C · U-NII 5.15-5.88 GHz": 1, "U-NII 5G": 1
                    };
                    var STATIC_STROKES = {
                        "rgba(168,180,202,0.26)": 1,
                        "rgba(148,163,192,0.28)": 1,
                        "rgba(255,255,255,0.085)": 1,
                        "rgba(168,180,202,0.55)": 1,
                        "rgba(45,204,211,0.14)": 1
                    };
                    function resetCounts() {
                        counts = {
                            bgStrokes: 0,
                            gridOvlStrokes: 0,
                            scopeStaticStrokes: 0,
                            scopeStaticTexts: 0,
                            scopeTerrainFills: 0,
                            bgBlits: 0,
                            gridOvlBlits: 0,
                            otherScopeBlits: 0,
                            path2dAllocs: 0
                        };
                    }
                    try {
                        Date.now = function() { return simNow; };
                        performance.now = function() { return simNow; };
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.hudScopeLoop();

                        var initBgRef = window.HUD_BG;
                        var initGridOvlRef = window.HUD_GRID_OVL;
                        var hasTerrCanvas = typeof window.HUD_TERRAIN !== "undefined";

                        CanvasRenderingContext2D.prototype.stroke = function() {
                            if (counts) {
                                if (this.canvas === window.HUD_BG) counts.bgStrokes++;
                                if (this.canvas === window.HUD_GRID_OVL) counts.gridOvlStrokes++;
                                if (this.canvas && this.canvas.id === "hudScopeC") {
                                    var ss = String(this.strokeStyle).replace(/\\s+/g, "");
                                    if (STATIC_STROKES[ss]) counts.scopeStaticStrokes++;
                                }
                            }
                            return origStroke.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fillText = function(txt) {
                            if (counts && this.canvas && this.canvas.id === "hudScopeC") {
                                if (STATIC_LABELS[String(txt)]) counts.scopeStaticTexts++;
                            }
                            return origFillText.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.drawImage = function(img) {
                            if (counts && this.canvas && this.canvas.id === "hudScopeC") {
                                if (img === window.HUD_BG) {
                                    counts.bgBlits++;
                                } else if (img === window.HUD_GRID_OVL) {
                                    counts.gridOvlBlits++;
                                } else if (img !== window.HUD_WF) {
                                    counts.otherScopeBlits++;
                                }
                            }
                            return origDrawImage.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fill = function() {
                            if (counts && this.fillStyle === "#000000" && this.canvas && this.canvas.id === "hudScopeC") {
                                counts.scopeTerrainFills++;
                            }
                            return origFill.apply(this, arguments);
                        };

                        function runMeasuredFrame() {
                            resetCounts();
                            window.__regStats.curHudPath2dAllocs = 0;
                            window.__regStats.hudRec = true;
                            window.hudScopeLoop();
                            window.__regStats.hudRec = false;
                            counts.path2dAllocs = window.__regStats.curHudPath2dAllocs;
                            return Object.assign({}, counts);
                        }

                        // 1. Steady-state cached frame (+16ms < 66.67ms)
                        simNow += 16;
                        var cachedFrame = runMeasuredFrame();

                        // 2. Dirty 15 Hz frame (+70ms >= 66.67ms)
                        simNow += 70;
                        var dirtyFrame = runMeasuredFrame();

                        // 3. resetHudScopeHistory() invalidates Path2D terrain cache
                        window.resetHudScopeHistory();
                        var dirtyAfterReset = window.HUD_TERRAIN_DIRTY;
                        simNow += 16;
                        var resetFrame = runMeasuredFrame();

                        // 4. Narrow viewport resize (< 440) and DPR switch (1x -> 2x) reuse HUD_BG canvas and rebuild Path2D cache
                        var sc = document.getElementById("hudScopeC");
                        var origDpr = sc._dpr;
                        var origPlot = Object.assign({}, window.HUD_SCOPE_PLOT);
                        window.updateHudScopePlot(360, 220);
                        sc._dpr = 2;
                        simNow += 16;
                        var resizeFrame = runMeasuredFrame();
                        var resizedMeta = {
                            sameBgElem: window.HUD_BG === initBgRef,
                            sameGridOvlElem: window.HUD_GRID_OVL === initGridOvlRef,
                            hasTerrCanvas: hasTerrCanvas,
                            bgW: window.HUD_BG.width,
                            bgH: window.HUD_BG.height,
                            bgLogW: window.HUD_BG._logW,
                            bgLogH: window.HUD_BG._logH,
                            bgDpr: window.HUD_BG._dpr,
                            gridOvlW: window.HUD_GRID_OVL.width,
                            gridOvlH: window.HUD_GRID_OVL.height,
                            gridOvlLogW: window.HUD_GRID_OVL._logW,
                            gridOvlLogH: window.HUD_GRID_OVL._logH,
                            gridOvlDpr: window.HUD_GRID_OVL._dpr,
                            fillsLen: window.HUD_TERRAIN_FILLS ? window.HUD_TERRAIN_FILLS.length : 0,
                            strokesLen: window.HUD_TERRAIN_STROKES ? window.HUD_TERRAIN_STROKES.length : 0
                        };

                        // Restore original plot and dpr
                        sc._dpr = origDpr;
                        window.updateHudScopePlot(origPlot.W, origPlot.H);

                        return {
                            cachedFrame: cachedFrame,
                            dirtyFrame: dirtyFrame,
                            dirtyAfterReset: dirtyAfterReset,
                            resetFrame: resetFrame,
                            resizeFrame: resizeFrame,
                            resizedMeta: resizedMeta
                        };
                    } finally {
                        window.__regStats.hudRec = false;
                        CanvasRenderingContext2D.prototype.stroke = origStroke;
                        CanvasRenderingContext2D.prototype.fillText = origFillText;
                        CanvasRenderingContext2D.prototype.drawImage = origDrawImage;
                        CanvasRenderingContext2D.prototype.fill = origFill;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            cf = res["cachedFrame"]
            self.assertEqual(cf["bgStrokes"], 0, f"Expected 0 HUD_BG strokes on cached frame: {cf}")
            self.assertEqual(cf["gridOvlStrokes"], 0, f"Expected 0 HUD_GRID_OVL strokes on cached frame: {cf}")
            self.assertEqual(cf["scopeStaticStrokes"], 0, f"Expected 0 static grid strokes on #hudScopeC: {cf}")
            self.assertEqual(cf["scopeStaticTexts"], 0, f"Expected 0 static axis/band fillText calls on #hudScopeC: {cf}")
            self.assertEqual(cf["bgBlits"], 1, f"Expected 1 HUD_BG blit on #hudScopeC: {cf}")
            self.assertEqual(cf["gridOvlBlits"], 1, f"Expected 1 HUD_GRID_OVL blit on #hudScopeC: {cf}")
            self.assertEqual(cf["otherScopeBlits"], 0, f"Expected 0 offscreen terrain blits on #hudScopeC: {cf}")
            self.assertEqual(cf["path2dAllocs"], 0, f"Expected 0 Path2D rebuilds on cached frame: {cf}")
            self.assertEqual(cf["scopeTerrainFills"], 8, f"Expected 8 direct terrain fills on #hudScopeC: {cf}")

            df = res["dirtyFrame"]
            self.assertEqual(df["bgStrokes"], 0, f"Expected 0 HUD_BG strokes on dirty 15 Hz frame: {df}")
            self.assertEqual(df["gridOvlStrokes"], 0, f"Expected 0 HUD_GRID_OVL strokes on dirty 15 Hz frame: {df}")
            self.assertEqual(df["bgBlits"], 1, f"Expected 1 HUD_BG blit on dirty 15 Hz frame: {df}")
            self.assertEqual(df["gridOvlBlits"], 1, f"Expected 1 HUD_GRID_OVL blit on dirty 15 Hz frame: {df}")
            self.assertEqual(df["otherScopeBlits"], 0, f"Expected 0 offscreen terrain blits on dirty 15 Hz frame: {df}")
            self.assertEqual(df["path2dAllocs"], 16, f"Expected 16 Path2D allocs on dirty 15 Hz frame: {df}")
            self.assertEqual(df["scopeTerrainFills"], 8)

            self.assertTrue(res["dirtyAfterReset"], "resetHudScopeHistory() must mark HUD_TERRAIN_DIRTY")
            self.assertEqual(res["resetFrame"]["path2dAllocs"], 16)
            self.assertEqual(res["resetFrame"]["scopeTerrainFills"], 8)

            self.assertGreater(res["resizeFrame"]["bgStrokes"], 0, "Expected HUD_BG rebuild on resize/DPR switch")
            self.assertGreater(res["resizeFrame"]["gridOvlStrokes"], 0, "Expected HUD_GRID_OVL rebuild on resize/DPR switch")
            self.assertEqual(res["resizeFrame"]["gridOvlBlits"], 1, "Expected 1 HUD_GRID_OVL blit on resize frame")
            self.assertEqual(res["resizeFrame"]["path2dAllocs"], 16, "Expected Path2D terrain cache rebuild on resize")
            self.assertEqual(res["resizeFrame"]["scopeTerrainFills"], 8)
            rm = res["resizedMeta"]
            self.assertFalse(rm["hasTerrCanvas"], "HUD_TERRAIN offscreen canvas must not exist")
            self.assertTrue(rm["sameBgElem"], "HUD_BG canvas element must be reused on resize")
            self.assertTrue(rm["sameGridOvlElem"], "HUD_GRID_OVL canvas element must be reused on resize")
            self.assertEqual(rm["bgLogW"], 360)
            self.assertEqual(rm["bgDpr"], 2)
            self.assertEqual(rm["bgW"], 720)
            self.assertEqual(rm["gridOvlLogW"], 360)
            self.assertEqual(rm["gridOvlDpr"], 2)
            self.assertEqual(rm["gridOvlW"], 720)
            self.assertEqual(rm["fillsLen"], 8)
            self.assertEqual(rm["strokesLen"], 8)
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
                        var origPerfNow = performance.now;
                        var origCons = window.HUD_CONS;
                        var origIsCached = window.IS_CACHED;
                        var origLastMsg = window.lastMsg;
                        var origUnshift = window.HUD_R.unshift;
                        var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                        var simNow = 1700000000000;
                        var ridgeShifts = 0;
                        var wfRows = 0;
                        var initPeak = 80.0;

                        try {
                            window.HUD_CONS = [];
                            window.IS_CACHED = false;
                            window.lastMsg = simNow;
                            window.HUD_LAST_TS = 0;
                            window.HUD_RIDGE_ACC = 0;
                            window.HUD_WF_TS = simNow;
                            for (var b = 0; b < window.HUD_BINS; b++) {
                                window.HUD_PK[b] = initPeak;
                            }

                            Date.now = function() { return simNow; };
                            performance.now = function() { return simNow; };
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
                            performance.now = origPerfNow;
                            Date.now = origDateNow;
                            window.HUD_CONS = origCons;
                            window.IS_CACHED = origIsCached;
                            window.lastMsg = origLastMsg;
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

    def test_hud_peaks_cache_reuse_in_place_flags_and_direct_reassignment(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            page.wait_for_timeout(300)
            page.locator("#enterB").click()
            page.wait_for_timeout(400)

            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origSin = Math.sin;
                    var origExp = Math.exp;
                    var origCons = window.HUD_CONS;
                    var origWatch = window.WATCH;
                    var origHover = window.HUD_HOVER;
                    var origPinned = window.HUD_PINNED_LOCK;
                    var simNow = 1700000200000;
                    try {
                        Date.now = function() { return simNow; };
                        performance.now = function() { return simNow; };
                        window.WATCH = {};
                        window.HUD_HOVER = null;
                        window.HUD_PINNED_LOCK = null;
                        var cList = [
                            { skey: "w:2", id: "AP-LOW", type: "WIFI BSS", mhz: 5180, sig: -68 },
                            { skey: "w:1", id: "AP-HIGH", type: "WIFI BSS", mhz: 2437, sig: -52 }
                        ];
                        window.updateHudScope(cList);
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        // Prime noise cache at t=0
                        window.hudScopeLoop();

                        var peaksRef0 = window.HUD_PEAKS;
                        var peak0Ref = peaksRef0[0];
                        var peak1Ref = peaksRef0[1];
                        var carrierIsF32 = window.HUD_CARRIER instanceof Float32Array;
                        var noiseIsF32 = window.HUD_NOISE instanceof Float32Array;
                        var initialPeakDbm = window.HUD_PEAK_DBM;
                        var mapHas1 = !!(window.HUD_CON_MAP && window.HUD_CON_MAP["w:1"] === cList[1]);
                        var sortedOrder = peaksRef0.map(function(p) { return p.c.skey; });

                        // Run 3 frames within the same 12 Hz noise bucket (+16ms each < 83.3ms)
                        var sinCalls = 0, expCalls = 0;
                        Math.sin = function() { sinCalls++; return origSin.apply(Math, arguments); };
                        Math.exp = function() { expCalls++; return origExp.apply(Math, arguments); };
                        for (var f = 1; f <= 3; f++) {
                            simNow += 16;
                            window.hudScopeLoop();
                        }
                        var sameRefSteady = (window.HUD_PEAKS === peaksRef0 && window.HUD_PEAKS[0] === peak0Ref && window.HUD_PEAKS[1] === peak1Ref);
                        var steadySin = sinCalls;
                        var steadyExp = expCalls;

                        // Mutate HUD_HOVER and WATCH; verify in-place flag update without reallocating HUD_PEAKS
                        window.HUD_HOVER = "w:2";
                        window.WATCH = { "w:1": 1 };
                        simNow += 16;
                        window.hudScopeLoop();
                        var sameRefAfterFlags = (window.HUD_PEAKS === peaksRef0 && window.HUD_PEAKS[0] === peak0Ref && window.HUD_PEAKS[1] === peak1Ref);
                        var flagsAfter = {
                            p0Watched: window.HUD_PEAKS[0].watched,
                            p0Hot: window.HUD_PEAKS[0].hot,
                            p1Hovered: window.HUD_PEAKS[1].hovered,
                            p1Hot: window.HUD_PEAKS[1].hot
                        };

                        // Directly reassign window.HUD_CONS without calling updateHudScope
                        window.HUD_CONS = [
                            { skey: "w:3", id: "AP-NEW", type: "WIFI BSS", mhz: 2462, sig: -45 }
                        ];
                        simNow += 16;
                        window.hudScopeLoop();
                        var rebuiltOnDirect = (
                            window.HUD_PEAKS !== peaksRef0 &&
                            window.HUD_PEAKS.length === 1 &&
                            window.HUD_PEAKS[0].c.skey === "w:3" &&
                            window.HUD_PEAK_DBM === -45 &&
                            !!(window.HUD_CON_MAP && window.HUD_CON_MAP["w:3"])
                        );

                        return {
                            carrierIsF32: carrierIsF32,
                            noiseIsF32: noiseIsF32,
                            initialPeakDbm: initialPeakDbm,
                            mapHas1: mapHas1,
                            sortedOrder: sortedOrder,
                            sameRefSteady: sameRefSteady,
                            steadySin: steadySin,
                            steadyExp: steadyExp,
                            sameRefAfterFlags: sameRefAfterFlags,
                            flagsAfter: flagsAfter,
                            rebuiltOnDirect: rebuiltOnDirect
                        };
                    } finally {
                        Math.sin = origSin;
                        Math.exp = origExp;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                        window.HUD_HOVER = origHover;
                        window.HUD_PINNED_LOCK = origPinned;
                        window.WATCH = origWatch;
                        window.updateHudScope(origCons);
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertTrue(res["carrierIsF32"], "HUD_CARRIER must be Float32Array")
            self.assertTrue(res["noiseIsF32"], "HUD_NOISE must be Float32Array")
            self.assertEqual(res["initialPeakDbm"], -52)
            self.assertTrue(res["mapHas1"], "HUD_CON_MAP must index contacts by skey")
            self.assertEqual(res["sortedOrder"], ["w:1", "w:2"])
            self.assertTrue(res["sameRefSteady"], "HUD_PEAKS array and objects must be reused across steady frames")
            self.assertEqual(res["steadySin"], 0, f"Expected 0 Math.sin calls within same 12 Hz tick, got {res['steadySin']}")
            self.assertEqual(res["steadyExp"], 0, f"Expected 0 Math.exp calls on steady frames, got {res['steadyExp']}")
            self.assertTrue(res["sameRefAfterFlags"], "Updating HUD_HOVER/WATCH must mutate peak flags in place")
            self.assertEqual(
                res["flagsAfter"],
                {"p0Watched": True, "p0Hot": True, "p1Hovered": True, "p1Hot": True},
            )
            self.assertTrue(res["rebuiltOnDirect"], "Direct window.HUD_CONS reassignment must rebuild cache")
        finally:
            ctx.close()

    def test_draw_op_rig_frame_rate_parity_and_no_hud_cons_rescan(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.add_init_script(
            """
            (function() {
                var origRAF = window.requestAnimationFrame.bind(window);
                window.__opRigCb = null;
                window.requestAnimationFrame = function(cb) {
                    if (cb && cb.name === "drawOpRig") {
                        window.__opRigCb = cb;
                        return 0;
                    }
                    return origRAF(cb);
                };
            })();
            """
        )
        _install_api_stubs(page)
        try:
            page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
            page.wait_for_timeout(300)

            res = page.evaluate(
                """() => {
                    function runOpSim(fps) {
                        var origDateNow = Date.now;
                        var simNow = 1766100000000;
                        var rafTs = 1000;
                        var frames = fps; // 1.0 second
                        var stepMs = 1000 / fps;
                        Date.now = function() { return simNow; };
                        try {
                            window.VIEW = "hud";
                            window.TM.on = false;
                            window.TM.play = false;
                            window.IS_CACHED = false;
                            window.lastMsg = simNow;
                            window.DRAWK = null;
                            var contacts = [
                                { skey: "w:1", id: "ALPHA", type: "WIFI BSS", mhz: 2437, sig: -48 },
                                { skey: "w:2", id: "BRAVO", type: "WIFI BSS", mhz: 5180, sig: -64 }
                            ];
                            window.updateHudScope(contacts);
                            window.HUD_HOVER = "w:2";

                            // Count any element reads on HUD_CONS during drawOpRig
                            var consReads = 0;
                            var baseCons = window.HUD_CONS;
                            var proxyCons = new Proxy(baseCons, {
                                get: function(target, prop) {
                                    if (prop === "0" || prop === "1") consReads++;
                                    return target[prop];
                                }
                            });
                            window.updateHudScope(proxyCons);
                            consReads = 0;

                            // Reset drawOpRig timing via leaving HUD once
                            window.VIEW = "map";
                            window.__opRigCb(rafTs);
                            window.VIEW = "hud";

                            // Trigger alertPulse = 1.0 and prime t=0
                            window._opPulse(1.0);
                            window.__opRigCb(rafTs);

                            // Count #opPeak textContent writes over 1.0s
                            var pkEl = document.getElementById("opPeak");
                            var desc = Object.getOwnPropertyDescriptor(Node.prototype, "textContent");
                            var domWrites = 0;
                            Object.defineProperty(pkEl, "textContent", {
                                configurable: true,
                                get: function() { return desc.get.call(this); },
                                set: function(v) { domWrites++; return desc.set.call(this, v); }
                            });

                            var pulseClearedAt = null;
                            var sawAnomalyState = false;
                            var origStroke = CanvasRenderingContext2D.prototype.stroke;
                            var lastBracketColor = null;
                            CanvasRenderingContext2D.prototype.stroke = function() {
                                if (this.canvas && this.canvas.id === "opCanvas" && this.lineWidth === 1.5) {
                                    lastBracketColor = String(this.strokeStyle).toLowerCase();
                                }
                                return origStroke.apply(this, arguments);
                            };
                            try {
                                for (var f = 1; f <= frames; f++) {
                                    rafTs += stepMs;
                                    simNow += stepMs;
                                    lastBracketColor = null;
                                    window.__opRigCb(rafTs);
                                    if (document.getElementById("opState").textContent === "ANOMALY LOCK") {
                                        sawAnomalyState = true;
                                    }
                                    if (pulseClearedAt === null && lastBracketColor && lastBracketColor !== "#e21b79") {
                                        pulseClearedAt = f / fps;
                                    }
                                }
                            } finally {
                                CanvasRenderingContext2D.prototype.stroke = origStroke;
                                delete pkEl.textContent;
                            }

                            return {
                                consReads: consReads,
                                domWrites: domWrites,
                                sawAnomalyState: sawAnomalyState,
                                pulseClearedAt: pulseClearedAt,
                                opPeak: document.getElementById("opPeak").textContent,
                                opFocus: document.getElementById("opFocus").textContent,
                                opState: document.getElementById("opState").textContent
                            };
                        } finally {
                            Date.now = origDateNow;
                        }
                    }

                    return { r60: runOpSim(60), r20: runOpSim(20) };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            for label, r in (("60fps", res["r60"]), ("20fps", res["r20"])):
                self.assertEqual(r["consReads"], 0, f"{label} drawOpRig must not rescan HUD_CONS elements: {r}")
                self.assertEqual(r["domWrites"], 4, f"{label} expected 4 bio DOM updates in 1.0s (250ms cadence), got {r['domWrites']}")
                self.assertEqual(r["opPeak"], "-48 dBm")
                self.assertEqual(r["opFocus"], "BRAVO")
                self.assertTrue(r["sawAnomalyState"], f"{label} expected ANOMALY LOCK state during alertPulse")
                self.assertEqual(r["opState"], "TARGET LOCK")
                self.assertIsNotNone(r["pulseClearedAt"])
                # alertPulse decays from 1.0 at 0.9/s, crossing 0.15 at ~0.944s
                self.assertAlmostEqual(r["pulseClearedAt"], 0.95, delta=0.06, msg=f"{label} pulse cleared at {r['pulseClearedAt']}s")
            self.assertAlmostEqual(
                res["r60"]["pulseClearedAt"],
                res["r20"]["pulseClearedAt"],
                delta=0.06,
                msg=f"60fps vs 20fps pulse decay mismatch: {res['r60']['pulseClearedAt']} vs {res['r20']['pulseClearedAt']}",
            )
        finally:
            ctx.close()

    def test_boot_canvas_recycled_typed_arrays_and_physics_parity(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            page.wait_for_timeout(300)
            res = page.evaluate(
                """() => {
                    function runBootSim(fps, durationSec) {
                        var origDateNow = Date.now;
                        var origSin = Math.sin;
                        var origExp = Math.exp;
                        var simNow = 1700000500000;
                        var frames = Math.round(fps * durationSec);
                        var stepMs = (durationSec * 1000) / frames;
                        var bp = window.__bootPerf;
                        var st = bp.getState();
                        var origUnshift = st.HIST_R.unshift;
                        var ridgeShifts = 0;
                        var expCalls = 0;
                        try {
                            Date.now = function() { return simNow; };
                            bp.setEmit([{ bin: 45, amp: 70, sig: -40, lbl: "TEST-AP" }]);
                            bp.resetState(simNow - 2000);
                            // Prime first frame at t=2.0s (all bins armed, dt=0)
                            bp.tick();
                            var initialSlices = st.HIST_R.slice();
                            st.HIST_R.unshift = function() {
                                ridgeShifts++;
                                return origUnshift.apply(this, arguments);
                            };
                            Math.exp = function() { expCalls++; return origExp.apply(Math, arguments); };

                            // Phase 1: spring rise toward 70 for 0.5s
                            var halfFrames = Math.round(frames / 2);
                            for (var f = 1; f <= halfFrames; f++) {
                                simNow += stepMs;
                                bp.tick();
                            }
                            var midVal = st.binVal[45];
                            var midPeak = st.binPeak[45];

                            // Phase 2: remove emitter and let peak decay for 0.5s
                            bp.setEmit([]);
                            for (var f2 = halfFrames + 1; f2 <= frames; f2++) {
                                simNow += stepMs;
                                bp.tick();
                            }
                            var endVal = st.binVal[45];
                            var endPeak = st.binPeak[45];

                            var allRecycled = st.HIST_R.length === st.HIST_SLICES && st.HIST_R.every(function(sl) {
                                return (sl instanceof Float32Array) && initialSlices.indexOf(sl) !== -1;
                            });

                            return {
                                midVal: midVal,
                                midPeak: midPeak,
                                endVal: endVal,
                                endPeak: endPeak,
                                peakDecay: midPeak - endPeak,
                                ridgeShifts: ridgeShifts,
                                expCalls: expCalls,
                                allRecycled: allRecycled,
                                typedBuffers: (
                                    st.binVal instanceof Float32Array &&
                                    st.binVel instanceof Float32Array &&
                                    st.binPeak instanceof Float32Array &&
                                    st.bootTarget instanceof Float32Array &&
                                    st.bootNoise instanceof Float32Array &&
                                    st.bootCarrier instanceof Float32Array
                                )
                            };
                        } finally {
                            st.HIST_R.unshift = origUnshift;
                            Math.sin = origSin;
                            Math.exp = origExp;
                            Date.now = origDateNow;
                        }
                    }

                    var r60 = runBootSim(60, 1.0);
                    var r20 = runBootSim(20, 1.0);
                    return { r60: r60, r20: r20 };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            for label, r in (("60fps", res["r60"]), ("20fps", res["r20"])):
                self.assertTrue(r["typedBuffers"], f"{label} bootCanvas buffers must be Float32Array")
                self.assertTrue(r["allRecycled"], f"{label} HIST_R slices must be recycled Float32Array instances")
                self.assertEqual(r["expCalls"], 0, f"{label} tick() must not call Math.exp per frame")
                self.assertTrue(14 <= r["ridgeShifts"] <= 15, f"{label} expected ~15 ridge shifts in 1.0s, got {r['ridgeShifts']}")
                self.assertAlmostEqual(r["midVal"], 70.0, delta=3.0, msg=f"{label} spring should settle near 70, got {r['midVal']}")
                self.assertAlmostEqual(r["peakDecay"], 3.0, delta=0.35, msg=f"{label} 0.5s peak decay at 6.0/s expected ~3.0, got {r['peakDecay']}")

            self.assertAlmostEqual(
                res["r60"]["midVal"],
                res["r20"]["midVal"],
                delta=1.5,
                msg=f"60fps vs 20fps spring rise mismatch: {res['r60']['midVal']} vs {res['r20']['midVal']}",
            )
            self.assertAlmostEqual(
                res["r60"]["peakDecay"],
                res["r20"]["peakDecay"],
                delta=0.25,
                msg=f"60fps vs 20fps boot peak decay mismatch: {res['r60']['peakDecay']} vs {res['r20']['peakDecay']}",
            )
            self.assertLessEqual(
                abs(res["r60"]["ridgeShifts"] - res["r20"]["ridgeShifts"]),
                1,
                f"60fps vs 20fps boot ridge shift mismatch: {res['r60']['ridgeShifts']} vs {res['r20']['ridgeShifts']}",
            )
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
