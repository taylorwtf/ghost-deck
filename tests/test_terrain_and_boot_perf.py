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
        self.assertIn("var HUD_TGT=(typeof Float32Array===\"function\")?new Float32Array(HUD_BINS):new Array(HUD_BINS);", self.html)
        self.assertIn("HUD_NOISE_TICK=0", self.html)

        hud_body = _extract_function_body(self.html, "function hudScopeLoop()")
        self.assertNotIn("Math.floor(now*12)", hud_body)
        self.assertIn("HUD_RIDGE_ACC%HUD_RIDGE_STEP_MS", hud_body)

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
        for name, body in (("hudScopeLoop", hud_body), ("tick", tick_body)):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")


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

    def test_hud_hitch_clamping_marker_alignment_noise_uniqueness_and_smoothing(self):
        ctx, page, errors = self._new_instrumented_page()
        try:
            page.wait_for_timeout(300)
            page.locator("#enterB").click()
            page.wait_for_timeout(400)

            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origCons = window.HUD_CONS;
                    var origUnshift = window.HUD_R.unshift;
                    var origMoveTo = Path2D.prototype.moveTo;
                    var origLineTo = Path2D.prototype.lineTo;
                    var origStroke = CanvasRenderingContext2D.prototype.stroke;
                    var origView = window.VIEW;

                    function slicesEqual(a, b) {
                        if (!a || !b || a.length !== b.length) return false;
                        for (var i = 0; i < a.length; i++) {
                            if (Math.abs(a[i] - b[i]) > 1e-6) return false;
                        }
                        return true;
                    }

                    try {
                        // 1. 250 ms frame hitch pushes at most 1 slice and leaves 0 duplicate leading slices
                        var simNow = 1700001000000;
                        Date.now = function() { return simNow; };
                        performance.now = function() { return simNow; };
                        window.HUD_CONS = [{ id: "HITCH-AP", skey: "hitch1", mhz: 2437, type: "wifi", sig: -60 }];
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.HUD_NOISE_TICK = 0;
                        window.hudScopeLoop(); // dt=0 prime
                        // Advance 4 frames at 60fps so HUD_R[0] has one non-zero slice
                        for (var p = 1; p <= 4; p++) {
                            simNow += 1000 / 60;
                            window.hudScopeLoop();
                        }
                        var pushesOnHitch = 0;
                        window.HUD_R.unshift = function() {
                            pushesOnHitch++;
                            return origUnshift.apply(this, arguments);
                        };
                        simNow += 250; // 250 ms hitch
                        window.hudScopeLoop();
                        var hitchAccAfter = window.HUD_RIDGE_ACC;
                        var hitchDupLeading = slicesEqual(window.HUD_R[0], window.HUD_R[1]);
                        window.HUD_R.unshift = origUnshift;

                        // 2. Marker alignment with rendered front contour on dt=0 and across +20 dBm RSSI jump
                        var pathPoints = new WeakMap();
                        var lastFrontPoints = null;
                        Path2D.prototype.moveTo = function(x, y) {
                            pathPoints.set(this, [{ x: x, y: y }]);
                            return origMoveTo.apply(this, arguments);
                        };
                        Path2D.prototype.lineTo = function(x, y) {
                            var pts = pathPoints.get(this);
                            if (pts) pts.push({ x: x, y: y });
                            return origLineTo.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.stroke = function(path) {
                            if (this.canvas && this.canvas.id === "hudScopeC" && path && this.lineWidth === 2 && pathPoints.has(path)) {
                                lastFrontPoints = pathPoints.get(path);
                            }
                            return origStroke.apply(this, arguments);
                        };

                        simNow = 1700002000000;
                        window.HUD_CONS = [{ id: "JUMP-AP", skey: "jump1", mhz: 2437, type: "wifi", sig: -65 }];
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.HUD_NOISE_TICK = 0;
                        for (var z = 0; z < window.HUD_BINS; z++) window.HUD_CUR[z] = 0;

                        window.hudScopeLoop(); // dt=0 primed frame
                        var pk0 = window.HUD_PEAKS[0];
                        var frame0Gap = Math.abs(pk0.y - lastFrontPoints[pk0.bn].y);
                        var frame0Cur = window.HUD_CUR[pk0.bn];

                        // Apply +20 dBm RSSI jump (-65 -> -45) and check 10 frames at 60fps
                        window.HUD_CONS = [{ id: "JUMP-AP", skey: "jump1", mhz: 2437, type: "wifi", sig: -45 }];
                        var jumpMaxGap = 0;
                        for (var jf = 1; jf <= 10; jf++) {
                            simNow += 1000 / 60;
                            window.hudScopeLoop();
                            var pkJ = window.HUD_PEAKS[0];
                            var gapJ = Math.abs(pkJ.y - lastFrontPoints[pkJ.bn].y);
                            if (gapJ > jumpMaxGap) jumpMaxGap = gapJ;
                        }

                        Path2D.prototype.moveTo = origMoveTo;
                        Path2D.prototype.lineTo = origLineTo;
                        CanvasRenderingContext2D.prototype.stroke = origStroke;

                        // 3. 3.0 s simulation at 60 fps yields 0 duplicate noise-floor slices
                        simNow = 1700003000000;
                        window.HUD_CONS = [];
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.HUD_NOISE_TICK = 0;
                        window.hudScopeLoop(); // prime
                        var pushedSlices = [];
                        window.HUD_R.unshift = function(sl) {
                            pushedSlices.push(Array.prototype.slice.call(sl));
                            return origUnshift.apply(this, arguments);
                        };
                        for (var nf = 1; nf <= 180; nf++) {
                            simNow = 1700003000000 + nf * (1000 / 60);
                            window.hudScopeLoop();
                        }
                        window.HUD_R.unshift = origUnshift;
                        var dupNoiseCount = 0;
                        for (var si = 1; si < pushedSlices.length; si++) {
                            if (slicesEqual(pushedSlices[si], pushedSlices[si - 1])) dupNoiseCount++;
                        }
                        var noiseTickAfter3s = window.HUD_NOISE_TICK;

                        // 4. +40 dBm emitter jump eases smoothly over multiple frames
                        simNow = 1700004000000;
                        window.HUD_CONS = [{ id: "SMOOTH-AP", skey: "sm1", mhz: 2437, type: "wifi", sig: -90 }];
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.HUD_NOISE_TICK = 0;
                        window.hudScopeLoop(); // prime at amp = 20
                        var smBin = window.HUD_PEAKS[0].bn;
                        var smStart = window.HUD_CUR[smBin];
                        window.HUD_CONS = [{ id: "SMOOTH-AP", skey: "sm1", mhz: 2437, type: "wifi", sig: -50 }]; // target amp = 60
                        var smTrace = [];
                        for (var sf = 1; sf <= 15; sf++) {
                            simNow += 1000 / 60;
                            window.hudScopeLoop();
                            smTrace.push(window.HUD_CUR[smBin]);
                        }

                        // 5. Leaving HUD resets HUD_LAST_TS, HUD_RIDGE_ACC, and HUD_NOISE_TICK
                        window.HUD_LAST_TS = 999999;
                        window.HUD_RIDGE_ACC = 33;
                        window.HUD_NOISE_TICK = 17;
                        window.VIEW = "map";
                        window.hudScopeLoop();
                        var exitReset = {
                            lastTs: window.HUD_LAST_TS,
                            ridgeAcc: window.HUD_RIDGE_ACC,
                            noiseTick: window.HUD_NOISE_TICK
                        };
                        window.VIEW = origView;

                        return {
                            tgtIsTyped: window.HUD_TGT instanceof Float32Array,
                            tgtLen: window.HUD_TGT.length,
                            pushesOnHitch: pushesOnHitch,
                            hitchAccAfter: hitchAccAfter,
                            ridgeStepMs: window.HUD_RIDGE_STEP_MS,
                            hitchDupLeading: hitchDupLeading,
                            frame0Gap: frame0Gap,
                            frame0Cur: frame0Cur,
                            jumpMaxGap: jumpMaxGap,
                            pushedCount: pushedSlices.length,
                            dupNoiseCount: dupNoiseCount,
                            noiseTickAfter3s: noiseTickAfter3s,
                            smStart: smStart,
                            smTrace: smTrace,
                            exitReset: exitReset
                        };
                    } finally {
                        window.HUD_R.unshift = origUnshift;
                        Path2D.prototype.moveTo = origMoveTo;
                        Path2D.prototype.lineTo = origLineTo;
                        CanvasRenderingContext2D.prototype.stroke = origStroke;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                        window.HUD_CONS = origCons;
                        window.VIEW = origView;
                    }
                }"""
            )

            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertTrue(res["tgtIsTyped"], "HUD_TGT must be a preallocated Float32Array")
            self.assertEqual(res["tgtLen"], 120)

            # Hitch clamping
            self.assertEqual(res["pushesOnHitch"], 1, f"Expected 1 push on 250ms hitch, got {res['pushesOnHitch']}")
            self.assertLess(res["hitchAccAfter"], res["ridgeStepMs"])
            self.assertFalse(res["hitchDupLeading"], "Hitch must not leave duplicate leading slices in HUD_R")

            # Marker alignment on dt=0 and across +20 dBm jump
            self.assertAlmostEqual(res["frame0Gap"], 0.0, places=6)
            self.assertAlmostEqual(res["frame0Cur"], 45.0, delta=0.5)
            self.assertAlmostEqual(res["jumpMaxGap"], 0.0, places=6)

            # Noise uniqueness over 3.0 s at 60 fps
            self.assertGreaterEqual(res["pushedCount"], 44)
            self.assertEqual(res["dupNoiseCount"], 0, "Expected 0 duplicate noise-floor slices over 3.0 s")
            self.assertEqual(res["noiseTickAfter3s"], res["pushedCount"])

            # Exponential smoothing on +40 dBm jump (20 -> 60)
            self.assertAlmostEqual(res["smStart"], 20.0, delta=0.5)
            self.assertGreater(res["smTrace"][0], 22.0, "Frame 1 should begin rising toward target")
            self.assertLess(res["smTrace"][0], 45.0, "Frame 1 must not snap 100% to target")
            for idx in range(1, len(res["smTrace"])):
                self.assertGreater(
                    res["smTrace"][idx],
                    res["smTrace"][idx - 1],
                    f"Smoothing trace must rise monotonically at frame {idx + 1}: {res['smTrace']}",
                )
            self.assertGreater(res["smTrace"][-1], 57.0, "Smoothing trace should converge near 60 within 15 frames")

            # Exit reset
            self.assertEqual(res["exitReset"]["lastTs"], 0)
            self.assertEqual(res["exitReset"]["ridgeAcc"], 0)
            self.assertEqual(res["exitReset"]["noiseTick"], 0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
