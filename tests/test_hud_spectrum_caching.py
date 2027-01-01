"""Regression tests for HUD spectrum peak/bin caching and wall-clock physics."""

import functools
import os
import re
import shutil
import subprocess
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


class TestHudSpectrumCachingStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.update_hud_body = _extract_function_body(cls.html, "function updateHudScope(cons)")
        cls.hud_loop_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.draw_op_body = _extract_function_body(cls.html, "function drawOpRig(now)")
        cls.rebuild_body = _extract_function_body(cls.html, "function rebuildHudScopeCache()")
        cls.refresh_flags_body = _extract_function_body(cls.html, "function refreshHudPeakFlags()")
        cls.refresh_coords_body = _extract_function_body(cls.html, "function refreshHudPeakCoords()")
        cls.sync_cache_body = _extract_function_body(cls.html, "function syncHudScopeCache()")

    def test_precomputed_kernel_and_cached_structures(self):
        self.assertIn("var HUD_GAUSS_KERNEL=[];", self.html)
        self.assertIn("var HUD_BASE_BINS=", self.html)
        self.assertIn("var HUD_NOISE_BINS=", self.html)
        self.assertIn("var HUD_NOISE_SEED=NaN;", self.html)
        self.assertIn("var HUD_PEAK_DBM=-Infinity", self.html)
        self.assertIn("HUD_CON_MAP={}", self.html)
        self.assertIn("var HUD_BINS=120,HUD_SLICES=8,HUD_R=[]", self.html)

        # hudScopeLoop fast path uses cached bins/peaks and never calls Math.exp
        self.assertNotIn("Math.exp(", self.hud_loop_body)
        self.assertNotIn("var peaks=[]", self.hud_loop_body)
        self.assertIn("syncHudScopeCache()", self.hud_loop_body)
        self.assertIn("nsSeed!==HUD_NOISE_SEED", self.hud_loop_body)
        self.assertIn("HUD_BASE_BINS", self.hud_loop_body)

        # rebuildHudScopeCache uses precomputed HUD_GAUSS_KERNEL and sorts peaks on data update
        self.assertNotIn("Math.exp(", self.rebuild_body)
        self.assertIn("HUD_GAUSS_KERNEL[", self.rebuild_body)
        self.assertIn("peaks.sort(function(a,b){return b.sig-a.sig;});", self.rebuild_body)

        # drawOpRig must not scan HUD_CONS per frame
        self.assertNotIn("HUD_CONS.length;i++", self.draw_op_body)
        self.assertIn("HUD_PEAK_DBM", self.draw_op_body)
        self.assertIn("HUD_CON_MAP", self.draw_op_body)

    def test_strict_chrome56_es5(self):
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bNumber\.isFinite\b", "Number.isFinite"),
        ]
        blocks = (
            ("updateHudScope", "function updateHudScope(cons)" + self.update_hud_body),
            ("hudScopeLoop", "function hudScopeLoop()" + self.hud_loop_body),
            ("drawOpRig", "function drawOpRig(now)" + self.draw_op_body),
            ("rebuildHudScopeCache", "function rebuildHudScopeCache()" + self.rebuild_body),
            ("refreshHudPeakFlags", "function refreshHudPeakFlags()" + self.refresh_flags_body),
            ("refreshHudPeakCoords", "function refreshHudPeakCoords()" + self.refresh_coords_body),
            ("syncHudScopeCache", "function syncHudScopeCache()" + self.sync_cache_body),
        )
        for name, src in blocks:
            for pat, label in forbidden:
                self.assertIsNone(
                    re.search(pat, src),
                    f"ES5 violation ({label}) found in {name}",
                )

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            combined = "\n".join(src for _, src in blocks)
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=combined,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed:\n{proc.stderr}",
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

    def _open_hud_page(self, intercept_op_rig=False):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        if intercept_op_rig:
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
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(350)
        return ctx, page, errors

    def test_hud_r_length_stable_peaks_cache_and_noise_gating(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origPerfNow = performance.now;
                    var origDateNow = Date.now;
                    var origExp = Math.exp;
                    var origSin = Math.sin;
                    var simNow = 1700000000000;
                    var expCallsUpdate = 0;
                    var expCallsLoop = 0;
                    var sinCallsSameSeed = 0;
                    var sinCallsNewSeed = 0;
                    try {
                        Date.now = function() { return simNow; };
                        performance.now = function() { return simNow; };
                        window.VIEW = "hud";
                        window.SCENE = "patrol";
                        window.TM.on = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.WATCH = {};
                        window.HUD_HOVER = null;
                        window.HUD_PINNED_LOCK = null;
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;

                        var cons = [
                            { skey: "w:low", id: "WEAK-AP", type: "WIFI BSS", mhz: 2412, sig: -78 },
                            { skey: "w:top", id: "STRONG-AP", type: "WIFI BSS", mhz: 5180, sig: -42 },
                            { skey: "l:mid", id: "LTE-CELL", type: "LTE CELL", mhz: 1950, sig: -60 }
                        ];

                        Math.exp = function() { expCallsUpdate++; return origExp.apply(Math, arguments); };
                        window.updateHudScope(cons);
                        Math.exp = origExp;

                        var peaksRefAfterUpdate = window.HUD_PEAKS;
                        var sortedSigs = peaksRefAfterUpdate.map(function(p) { return p.sig; });
                        var cachedPeakDbm = window.HUD_PEAK_DBM;
                        var mapHasTop = !!(window.HUD_CON_MAP && window.HUD_CON_MAP["w:top"]);
                        var baseBinsMax = 0;
                        for (var b = 0; b < window.HUD_BASE_BINS.length; b++) {
                            if (window.HUD_BASE_BINS[b] > baseBinsMax) baseBinsMax = window.HUD_BASE_BINS[b];
                        }

                        // Prime frame at t = 1000.000s (nsSeed = 12000)
                        simNow = 1000000;
                        window.hudScopeLoop();

                        // 4 frames within the SAME 12Hz noise tick (< 83.33ms total)
                        var sameRefAll = true;
                        Math.exp = function() { expCallsLoop++; return origExp.apply(Math, arguments); };
                        Math.sin = function() { sinCallsSameSeed++; return origSin.apply(Math, arguments); };
                        for (var f = 1; f <= 4; f++) {
                            simNow = 1000000 + f * 16; // 1000.016..1000.064 -> floor(now*12) === 12000
                            window.hudScopeLoop();
                            if (window.HUD_PEAKS !== peaksRefAfterUpdate) sameRefAll = false;
                        }
                        Math.sin = origSin;

                        // Next frame crosses into next 12Hz tick (1000.100s -> nsSeed = 12001)
                        Math.sin = function() { sinCallsNewSeed++; return origSin.apply(Math, arguments); };
                        simNow = 1000100;
                        window.hudScopeLoop();
                        Math.sin = origSin;
                        Math.exp = origExp;

                        var sameRefAfterSeedTick = (window.HUD_PEAKS === peaksRefAfterUpdate);

                        return {
                            hudRLen: window.HUD_R.length,
                            gaussLen: window.HUD_GAUSS_KERNEL.length,
                            sortedSigs: sortedSigs,
                            cachedPeakDbm: cachedPeakDbm,
                            mapHasTop: mapHasTop,
                            baseBinsMax: baseBinsMax,
                            expCallsUpdate: expCallsUpdate,
                            expCallsLoop: expCallsLoop,
                            sinCallsSameSeed: sinCallsSameSeed,
                            sinCallsNewSeed: sinCallsNewSeed,
                            sameRefAll: sameRefAll,
                            sameRefAfterSeedTick: sameRefAfterSeedTick
                        };
                    } finally {
                        Math.exp = origExp;
                        Math.sin = origSin;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["hudRLen"], 8)
            self.assertEqual(res["gaussLen"], 11)
            self.assertEqual(res["sortedSigs"], [-42, -60, -78])
            self.assertEqual(res["cachedPeakDbm"], -42)
            self.assertTrue(res["mapHasTop"])
            self.assertGreater(res["baseBinsMax"], 60)
            self.assertEqual(res["expCallsUpdate"], 0, "Expected 0 Math.exp calls during updateHudScope")
            self.assertEqual(res["expCallsLoop"], 0, "Expected 0 Math.exp calls during hudScopeLoop")
            self.assertEqual(res["sinCallsSameSeed"], 0, "Expected 0 Math.sin calls while nsSeed unchanged")
            self.assertGreaterEqual(res["sinCallsNewSeed"], 120, "Expected noise recompute when nsSeed advances")
            self.assertTrue(res["sameRefAll"], "Expected HUD_PEAKS reference to remain stable across frames")
            self.assertTrue(res["sameRefAfterSeedTick"], "Expected HUD_PEAKS reference to remain stable across noise ticks")
        finally:
            ctx.close()

    def test_watch_fm_and_hover_update_cached_peak_flags_in_place(self):
        ctx, page, errors = self._open_hud_page()
        try:
            # Mock /api/meta to return a watched key
            page.route(
                "**/api/meta*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"watch":["w:watched"],"occ":{},"presence_1h":2}',
                ),
            )
            res = page.evaluate(
                """async () => {
                    window.VIEW = "hud";
                    window.WATCH = {};
                    window.HUD_HOVER = null;
                    window.HUD_PINNED_LOCK = null;

                    var cons = [
                        { skey: "w:watched", id: "WATCH-AP", type: "WIFI BSS", mhz: 2437, sig: -52 },
                        { skey: "w:hover", id: "HOVER-AP", type: "WIFI BSS", mhz: 5220, sig: -48 }
                    ];
                    window.updateHudScope(cons);
                    var peaksRef = window.HUD_PEAKS;

                    function findPeak(k) {
                        for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                            if (window.HUD_PEAKS[i].c.skey === k) return window.HUD_PEAKS[i];
                        }
                        return null;
                    }

                    var initWatchedHot = findPeak("w:watched").hot;
                    var initHoverHot = findPeak("w:hover").hot;

                    // Trigger fm() to update WATCH from /api/meta
                    window.fm("hud");
                    await new Promise(function(r) { setTimeout(r, 120); });

                    var afterFmRefSame = (window.HUD_PEAKS === peaksRef);
                    var afterFmWatched = findPeak("w:watched").watched;
                    var afterFmWatchedHot = findPeak("w:watched").hot;

                    // Simulate hover over the second peak on #hudScopeC
                    var sc = document.getElementById("hudScopeC");
                    var rect = sc.getBoundingClientRect();
                    var hoverPk = findPeak("w:hover");
                    var scaleX = rect.width / (window.HUD_SCOPE_PLOT.W || 1818);
                    var scaleY = rect.height / (window.HUD_SCOPE_PLOT.H || 404);
                    var clientX = rect.left + hoverPk.x * scaleX;
                    var clientY = rect.top + Math.max(20, hoverPk.y) * scaleY;
                    sc.dispatchEvent(new MouseEvent("mousemove", { clientX: clientX, clientY: clientY, bubbles: true }));

                    var afterHoverRefSame = (window.HUD_PEAKS === peaksRef);
                    var afterHoverKey = window.HUD_HOVER;
                    var afterHoverFlag = findPeak("w:hover").hovered;
                    var afterHoverHot = findPeak("w:hover").hot;

                    // Clear hover via mouseleave
                    sc.dispatchEvent(new MouseEvent("mouseleave", { bubbles: true }));
                    var afterLeaveHot = findPeak("w:hover").hot;

                    return {
                        initWatchedHot: initWatchedHot,
                        initHoverHot: initHoverHot,
                        afterFmRefSame: afterFmRefSame,
                        afterFmWatched: afterFmWatched,
                        afterFmWatchedHot: afterFmWatchedHot,
                        afterHoverRefSame: afterHoverRefSame,
                        afterHoverKey: afterHoverKey,
                        afterHoverFlag: afterHoverFlag,
                        afterHoverHot: afterHoverHot,
                        afterLeaveHot: afterLeaveHot
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertFalse(res["initWatchedHot"])
            self.assertFalse(res["initHoverHot"])
            self.assertTrue(res["afterFmRefSame"], "fm() should refresh flags without reallocating HUD_PEAKS")
            self.assertTrue(res["afterFmWatched"])
            self.assertTrue(res["afterFmWatchedHot"])
            self.assertTrue(res["afterHoverRefSame"], "hover should refresh flags without reallocating HUD_PEAKS")
            self.assertEqual(res["afterHoverKey"], "w:hover")
            self.assertTrue(res["afterHoverFlag"])
            self.assertTrue(res["afterHoverHot"])
            self.assertFalse(res["afterLeaveHot"])
        finally:
            ctx.close()

    def test_wall_clock_peak_decay_and_dt_clamping(self):
        ctx, page, errors = self._open_hud_page()
        try:
            res = page.evaluate(
                """() => {
                    var origPerfNow = performance.now;
                    var origDateNow = Date.now;
                    var simNow = 2000000;
                    try {
                        Date.now = function() { return simNow; };
                        performance.now = function() { return simNow; };
                        window.VIEW = "hud";
                        window.SCENE = "patrol";
                        window.TM.on = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.updateHudScope([]);
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;

                        // Prime frame
                        window.hudScopeLoop();
                        window.HUD_PK[10] = 80.0;

                        // Simulate a 2000ms tab-switch stall -> dt must clamp to 0.25s => 4.8 * 0.25 = 1.2 decay
                        simNow += 2000;
                        window.hudScopeLoop();
                        var decayAfterStall = 80.0 - window.HUD_PK[10];

                        // Simulate 1.0s at 20fps (20 steps of 50ms) => 4.8 units decay
                        window.HUD_PK[10] = 80.0;
                        for (var f = 0; f < 20; f++) {
                            simNow += 50;
                            window.hudScopeLoop();
                        }
                        var decay20fps = 80.0 - window.HUD_PK[10];

                        return {
                            decayAfterStall: decayAfterStall,
                            decay20fps: decay20fps
                        };
                    } finally {
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertAlmostEqual(res["decayAfterStall"], 1.2, delta=0.05)
            self.assertAlmostEqual(res["decay20fps"], 4.8, delta=0.05)
        finally:
            ctx.close()

    def test_draw_op_rig_uses_cached_peaks_and_handles_edge_cases(self):
        ctx, page, errors = self._open_hud_page(intercept_op_rig=True)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var simNow = 1766000000000;
                    var rafTs = 1000;
                    Date.now = function() { return simNow; };
                    try {
                        window.VIEW = "hud";
                        window.SCENE = "patrol";
                        window.TM.on = false;
                        window.TM.play = false;
                        window.IS_CACHED = false;
                        window.lastMsg = simNow;
                        window.HUD_HOVER = null;
                        window.HUD_PINNED_LOCK = null;
                        window.DRAWK = null;
                        window.DW = null;

                        function stepOp(ms) {
                            rafTs += ms;
                            simNow += ms;
                            window.lastMsg = simNow;
                            window.__opRigCb(rafTs);
                        }

                        // 1. Active contacts via updateHudScope -> cached peak & hover focus
                        window.updateHudScope([
                            { skey: "w:1", id: "ALPHA-NET", type: "WIFI BSS", mhz: 2437, sig: -44 },
                            { skey: "w:2", id: "BRAVO-NET", type: "WIFI BSS", mhz: 5180, sig: -68 }
                        ]);
                        stepOp(16);
                        stepOp(250);
                        var activePeak = document.getElementById("opPeak").textContent;
                        var activeFocus = document.getElementById("opFocus").textContent;
                        var activeState = document.getElementById("opState").textContent;

                        // 2. Hover focus via HUD_CON_MAP
                        window.HUD_HOVER = "w:2";
                        stepOp(250);
                        var hoverFocus = document.getElementById("opFocus").textContent;

                        // 3. DRAWK drawer override
                        window.DRAWK = "w:drawer";
                        window.DW = { facts: { ssid: "CORP-DRAWER" } };
                        stepOp(250);
                        var drawerFocus = document.getElementById("opFocus").textContent;
                        window.DRAWK = null;
                        window.DW = null;
                        window.HUD_HOVER = null;

                        // 4. Invalid signals (null, 0, -200, -250) -> -- dBm and WIDEBAND SCAN
                        window.updateHudScope([
                            { skey: "w:n1", id: "NULL-SIG", type: "WIFI BSS", mhz: 2437, sig: null },
                            { skey: "w:n2", id: "ZERO-SIG", type: "WIFI BSS", mhz: 2437, sig: 0 },
                            { skey: "w:n3", id: "LOW-SIG", type: "WIFI BSS", mhz: 2437, sig: -200 },
                            { skey: "w:n4", id: "BELOW-SIG", type: "WIFI BSS", mhz: 2437, sig: -250 }
                        ]);
                        stepOp(250);
                        var invalidPeak = document.getElementById("opPeak").textContent;
                        var invalidFocus = document.getElementById("opFocus").textContent;

                        // 5. Empty HUD_CONS -> -- dBm, WIDEBAND SCAN, STANDBY
                        window.updateHudScope([]);
                        stepOp(250);
                        var emptyPeak = document.getElementById("opPeak").textContent;
                        var emptyFocus = document.getElementById("opFocus").textContent;
                        var emptyState = document.getElementById("opState").textContent;

                        return {
                            activePeak: activePeak,
                            activeFocus: activeFocus,
                            activeState: activeState,
                            hoverFocus: hoverFocus,
                            drawerFocus: drawerFocus,
                            invalidPeak: invalidPeak,
                            invalidFocus: invalidFocus,
                            emptyPeak: emptyPeak,
                            emptyFocus: emptyFocus,
                            emptyState: emptyState
                        };
                    } finally {
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertEqual(res["activePeak"], "-44 dBm")
            self.assertEqual(res["activeFocus"], "WIDEBAND SCAN")
            self.assertEqual(res["activeState"], "TRACKING 2")
            self.assertEqual(res["hoverFocus"], "BRAVO-NET")
            self.assertEqual(res["drawerFocus"], "CORP-DRAWER")
            self.assertEqual(res["invalidPeak"], "-- dBm")
            self.assertEqual(res["invalidFocus"], "WIDEBAND SCAN")
            self.assertEqual(res["emptyPeak"], "-- dBm")
            self.assertEqual(res["emptyFocus"], "WIDEBAND SCAN")
            self.assertEqual(res["emptyState"], "STANDBY")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
