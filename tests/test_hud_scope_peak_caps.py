"""Regression tests for HUD scope peak-hold caps on local maxima with bin-clamped width."""

import functools
import json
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


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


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


def _run_node(script_body):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    proc = subprocess.run(
        [node],
        input=script_body,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestHudScopePeakCapsStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_loop_src = _extract_function_full(cls.html, "function hudScopeLoop()")

    def test_hud_scope_loop_is_strict_es5_and_parses_in_node(self):
        forbidden = [
            (r"\blet\s+", "ES6 let"),
            (r"\bconst\s+", "ES6 const"),
            (r"=>", "ES6 arrow function"),
            (r"`", "ES6 template literal"),
            (r"\bclass\s+", "ES6 class"),
            (r"\basync\s+", "ES2017 async"),
            (r"\bawait\s+", "ES2017 await"),
            (r"\?\.", "ES2020 optional chaining"),
            (r"\?\?", "ES2020 nullish coalescing"),
            (r"\.\.\.", "ES6 spread/rest"),
            (r"\bNumber\.isFinite\b", "ES6 Number.isFinite"),
        ]
        for pat, desc in forbidden:
            self.assertIsNone(
                re.search(pat, self.hud_loop_src),
                f"Found non-ES5 syntax ({desc}) in hudScopeLoop",
            )

        # Verify threshold, local maximum gating, and bin-clamped capW
        self.assertIn("pk>3.8", self.hud_loop_src)
        self.assertIn("pk>=pkL&&pk>pkR", self.hud_loop_src)
        self.assertIn("Math.max(2,Math.min(4,Math.floor(pW*invHudBins)))", self.hud_loop_src)

        res = _run_node(
            "new Function("
            + json.dumps(self.hud_loop_src)
            + "); console.log(JSON.stringify({ok:true}));"
        )
        self.assertTrue(res["ok"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopePeakCapsBrowser(unittest.TestCase):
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

    def _open_hud_page(self, width=1280, height=800):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.wait_for_timeout(200)
        page.locator("#enterB").click()
        page.wait_for_timeout(300)
        # Freeze live polling/WS updates so tests control HUD_CONS deterministically
        page.evaluate(
            """() => {
                window.poll = function() {};
                window.connect = function() {};
            }"""
        )
        return ctx, page, errors

    def _capture_caps(self, page, emitters, frames=4, dt_ms=50, reset_first=True):
        return page.evaluate(
            """(arg) => {
                var origDateNow = Date.now;
                var origPerfNow = performance.now;
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                var simNow = 1766100000000;
                Date.now = function() { return simNow; };
                performance.now = function() { return simNow; };
                try {
                    if (arg.resetFirst && typeof window.resetHudScopeHistory === 'function') {
                        window.resetHudScopeHistory();
                    }
                    window.HUD_CONS = arg.emitters;
                    window.HUD_LAST_TS = 0;
                    var lastCaps = [];
                    CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                        if (
                            this.canvas &&
                            this.canvas.id === 'hudScopeC' &&
                            rh === 2 &&
                            typeof this.fillStyle === 'string' &&
                            this.fillStyle.indexOf('255, 255, 255') !== -1
                        ) {
                            lastCaps.push({ x: rx, y: ry, w: rw, h: rh });
                        }
                        return origFillRect.call(this, rx, ry, rw, rh);
                    };
                    for (var f = 0; f < arg.frames; f++) {
                        lastCaps = [];
                        simNow += arg.dtMs;
                        window.hudScopeLoop();
                    }
                    var pW = window.HUD_SCOPE_PLOT.pR - window.HUD_SCOPE_PLOT.pL;
                    var pxPerBin = pW / (window.HUD_BINS - 1);
                    return {
                        caps: lastCaps,
                        pW: pW,
                        pL: window.HUD_SCOPE_PLOT.pL,
                        pxPerBin: pxPerBin,
                        maxPk: Math.max.apply(null, window.HUD_PK)
                    };
                } finally {
                    CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                    performance.now = origPerfNow;
                    Date.now = origDateNow;
                }
            }""",
            {
                "emitters": emitters,
                "frames": frames,
                "dtMs": dt_ms,
                "resetFirst": reset_first,
            },
        )

    def test_empty_noise_renders_zero_caps(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = self._capture_caps(page, [], frames=10, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res["caps"]), 0)
            self.assertLess(res["maxPk"], 3.4)
        finally:
            ctx.close()

    def test_three_emitters_and_four_strong_emitters_render_one_cap_each(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            three_emitters = [
                {"skey": "lte:1", "id": "LTE_B12", "type": "LTE CELL", "mhz": 739, "sig": -65},
                {"skey": "wifi:1", "id": "HOME_2G", "type": "WIFI", "mhz": 2437, "sig": -42},
                {"skey": "wifi:2", "id": "STUDIO_5G", "type": "WIFI", "mhz": 5240, "sig": -55},
            ]
            res3 = self._capture_caps(page, three_emitters, frames=6, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res3["caps"]), 3)
            for cap in res3["caps"]:
                self.assertEqual(cap["w"], 4)
                self.assertEqual(cap["h"], 2)

            four_strong = [
                {"skey": "lte:1", "id": "LTE_STRONG", "type": "LTE CELL", "mhz": 880, "sig": -18},
                {"skey": "wifi:1", "id": "AP_CH1", "type": "WIFI", "mhz": 2412, "sig": -20},
                {"skey": "wifi:2", "id": "AP_CH11", "type": "WIFI", "mhz": 2462, "sig": -22},
                {"skey": "wifi:3", "id": "AP_5G", "type": "WIFI", "mhz": 5745, "sig": -15},
            ]
            res4 = self._capture_caps(page, four_strong, frames=6, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res4["caps"]), 4)
            for cap in res4["caps"]:
                self.assertEqual(cap["w"], 4)
                self.assertEqual(cap["h"], 2)
        finally:
            ctx.close()

    def test_decaying_burst_ap_keeps_single_cap_without_decay_pyramid(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var simNow = 1766200000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        var steady = [
                            { skey: "wifi:a", id: "STEADY_2G", type: "WIFI", mhz: 2412, sig: -48 },
                            { skey: "wifi:b", id: "STEADY_5G", type: "WIFI", mhz: 5240, sig: -52 }
                        ];
                        var withBurst = steady.concat([
                            { skey: "wifi:burst", id: "BURST_AP", type: "WIFI", mhz: 2462, sig: -24 }
                        ]);
                        var lastCaps = [];
                        CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                            if (
                                this.canvas &&
                                this.canvas.id === 'hudScopeC' &&
                                rh === 2 &&
                                typeof this.fillStyle === 'string' &&
                                this.fillStyle.indexOf('255, 255, 255') !== -1
                            ) {
                                lastCaps.push({ x: rx, y: ry, w: rw, h: rh });
                            }
                            return origFillRect.call(this, rx, ry, rw, rh);
                        };
                        // Saturate HUD_PK with BURST_AP present
                        window.HUD_CONS = withBurst;
                        for (var f = 0; f < 4; f++) {
                            lastCaps = [];
                            simNow += 50;
                            window.hudScopeLoop();
                        }
                        var capsDuringBurst = lastCaps.length;

                        // Remove BURST_AP and advance 20 frames (2.0s -> ~9.6 decay) so peak is still elevated
                        window.HUD_CONS = steady;
                        var decayCounts = [];
                        for (var d = 0; d < 20; d++) {
                            lastCaps = [];
                            simNow += 100;
                            window.hudScopeLoop();
                            decayCounts.push(lastCaps.length);
                        }
                        var burstBin = window.hudMapBin(2462, "WIFI");
                        return {
                            capsDuringBurst: capsDuringBurst,
                            decayCounts: decayCounts,
                            burstPkAfterDecay: window.HUD_PK[burstBin]
                        };
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["capsDuringBurst"], 3)
            self.assertGreater(res["burstPkAfterDecay"], 50.0)
            self.assertEqual(set(res["decayCounts"]), {3})
        finally:
            ctx.close()

    def test_weak_carriers_at_minus_98_and_minus_110_dbm_render_caps(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            weak_98 = [
                {"skey": "wifi:w98", "id": "WEAK_98", "type": "WIFI", "mhz": 2437, "sig": -98},
            ]
            res98 = self._capture_caps(page, weak_98, frames=4, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res98["caps"]), 1)

            weak_110 = [
                {"skey": "wifi:w110", "id": "WEAK_110", "type": "WIFI", "mhz": 5240, "sig": -110},
            ]
            res110 = self._capture_caps(page, weak_110, frames=4, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res110["caps"]), 1)
        finally:
            ctx.close()

    def test_mobile_390x844_clamps_cap_width_to_bin_spacing(self):
        ctx, page, errors = self._open_hud_page(390, 844)
        try:
            emitters = [
                {"skey": "lte:1", "id": "LTE_M", "type": "LTE CELL", "mhz": 739, "sig": -55},
                {"skey": "wifi:1", "id": "WIFI_2G", "type": "WIFI", "mhz": 2437, "sig": -38},
                {"skey": "wifi:2", "id": "WIFI_5G", "type": "WIFI", "mhz": 5240, "sig": -45},
            ]
            res = self._capture_caps(page, emitters, frames=5, dt_ms=50, reset_first=True)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(len(res["caps"]), 3)
            self.assertLess(res["pxPerBin"], 3.0)
            for cap in res["caps"]:
                self.assertLessEqual(cap["w"], res["pxPerBin"])
                self.assertEqual(cap["w"], 2)
                self.assertEqual(cap["h"], 2)
        finally:
            ctx.close()

    def test_boundary_bins_and_tied_plateaus_emit_single_cap(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var simNow = 1766300000000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simNow; };
                    try {
                        window.resetHudScopeHistory();
                        window.HUD_CONS = [];
                        window.HUD_LAST_TS = 0;
                        // Seed boundary bin 0, a 3-bin flat plateau at 50..52, and boundary bin HUD_BINS-1
                        window.HUD_PK[0] = 40;
                        window.HUD_PK[50] = 60;
                        window.HUD_PK[51] = 60;
                        window.HUD_PK[52] = 60;
                        window.HUD_PK[window.HUD_BINS - 1] = 45;
                        var caps = [];
                        CanvasRenderingContext2D.prototype.fillRect = function(rx, ry, rw, rh) {
                            if (
                                this.canvas &&
                                this.canvas.id === 'hudScopeC' &&
                                rh === 2 &&
                                typeof this.fillStyle === 'string' &&
                                this.fillStyle.indexOf('255, 255, 255') !== -1
                            ) {
                                caps.push({ x: rx, y: ry, w: rw, h: rh });
                            }
                            return origFillRect.call(this, rx, ry, rw, rh);
                        };
                        window.hudScopeLoop();
                        return { count: caps.length, caps: caps };
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["count"], 3)
        finally:
            ctx.close()

    def test_sleep_mode_decays_peaks_across_quiet_snapshots(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var simNow = 1766400000000;
                    var simMono = 10000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };
                    try {
                        window.applyScene("sleep");
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.HUD_RAF = 0;

                        var hot = [
                            { skey: "wifi:hot", id: "HOT_AP", type: "WIFI", mhz: 2437, sig: -20 }
                        ];
                        var hotBin = window.hudMapBin(2437, "WIFI");
                        window.updateHudScope(hot);
                        window.hudScopeLoop();
                        var pkInitial = window.HUD_PK[hotBin];
                        var lastTsAfterSeed = window.HUD_LAST_TS;

                        // Deliver 5 quiet snapshots spaced 2.0s apart (10.0s total -> 48.0 decay at 4.8/s)
                        var pkTrace = [];
                        for (var s = 0; s < 5; s++) {
                            simNow += 2000;
                            simMono += 2000;
                            window.updateHudScope([]);
                            window.hudScopeLoop();
                            pkTrace.push(window.HUD_PK[hotBin]);
                        }
                        var pkAfter10s = window.HUD_PK[hotBin];

                        // Leaving HUD view must reset HUD_LAST_TS while off-tab and apply elapsed absence decay on return
                        var pkBeforeLeave = window.HUD_PK[hotBin];
                        window.VIEW = "map";
                        window.hudScopeLoop();
                        var lastTsOffTab = window.HUD_LAST_TS;
                        simNow += 4000;
                        simMono += 4000;
                        window.VIEW = "hud";
                        window.updateHudScope([]);
                        window.hudScopeLoop();
                        var pkImmediatelyOnReturn = window.HUD_PK[hotBin];
                        var backSliceMaxOnReturn = 0;
                        for (var r = 1; r < window.HUD_R.length; r++) {
                            for (var b = 0; b < window.HUD_R[r].length; b++) {
                                if (window.HUD_R[r][b] > backSliceMaxOnReturn) backSliceMaxOnReturn = window.HUD_R[r][b];
                            }
                        }

                        return {
                            hotBin: hotBin,
                            pkInitial: pkInitial,
                            lastTsAfterSeed: lastTsAfterSeed,
                            pkTrace: pkTrace,
                            pkAfter10s: pkAfter10s,
                            pkBeforeLeave: pkBeforeLeave,
                            lastTsOffTab: lastTsOffTab,
                            pkImmediatelyOnReturn: pkImmediatelyOnReturn,
                            backSliceMaxOnReturn: backSliceMaxOnReturn
                        };
                    } finally {
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertAlmostEqual(res["pkInitial"], 90.0, delta=0.05)
            self.assertGreater(res["lastTsAfterSeed"], 0)
            # Each 2.0s snapshot decays by 9.6 units (5 * 9.6 = 48.0 -> 90 - 48 = 42)
            self.assertAlmostEqual(res["pkAfter10s"], 42.0, delta=0.2)
            for idx in range(1, len(res["pkTrace"])):
                self.assertLess(res["pkTrace"][idx], res["pkTrace"][idx - 1])
            self.assertEqual(res["lastTsOffTab"], 0)
            # 4000ms off-tab absence decays HUD_PK by 4.0 * 4.8 = 19.2 units and flushes stale ridges
            self.assertAlmostEqual(
                res["pkBeforeLeave"] - res["pkImmediatelyOnReturn"],
                19.2,
                delta=0.1,
            )
            self.assertEqual(res["backSliceMaxOnReturn"], 0.0)
        finally:
            ctx.close()

    def test_sleep_mode_hover_preserves_ridges_and_sweep_and_patrol_transition(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var origUnshift = window.HUD_R.unshift;
                    var origMoveTo = CanvasRenderingContext2D.prototype.moveTo;
                    var simNow = 1766500000000;
                    var simMono = 25000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };
                    try {
                        var emitters = [
                            { skey: "wifi:a", id: "SLEEP_2G", type: "WIFI", mhz: 2437, sig: -35 },
                            { skey: "wifi:b", id: "SLEEP_5G", type: "WIFI", mhz: 5240, sig: -48 }
                        ];
                        var scopeC = document.getElementById("hudScopeC");
                        var lastSweepX = null;
                        CanvasRenderingContext2D.prototype.moveTo = function(mx, my) {
                            if (this.canvas === scopeC && my === 25) {
                                lastSweepX = mx - 0.5;
                            }
                            return origMoveTo.call(this, mx, my);
                        };

                        function sweepUFromX(sx) {
                            var pL = window.HUD_SCOPE_PLOT.pL;
                            var pW = window.HUD_SCOPE_PLOT.pR - pL;
                            return (sx - pL) / pW;
                        }

                        // Run Patrol first so HUD_SLEEP_NOW tracks live monotonic time
                        window.applyScene("patrol");
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.HUD_RAF = 0;
                        window.updateHudScope(emitters);
                        for (var p = 0; p < 4; p++) {
                            simNow += 70;
                            simMono += 70;
                            window.hudScopeLoop();
                        }
                        var patrolSweepU = sweepUFromX(lastSweepX);
                        var sleepNowBeforeSwitch = window.HUD_SLEEP_NOW;

                        // Switch Patrol -> Sleep via applyScene: sweep must not snap to 0 and no extra ridge push
                        var switchPushes = 0;
                        window.HUD_R.unshift = function() {
                            switchPushes++;
                            return origUnshift.apply(this, arguments);
                        };
                        simNow += 500;
                        simMono += 500;
                        window.applyScene("sleep");
                        window.hudScopeLoop();
                        var afterSwitchSweepU = sweepUFromX(lastSweepX);
                        var sleepNowAfterSwitch = window.HUD_SLEEP_NOW;

                        // Deliver one telemetry snapshot in Sleep mode -> pushes 1 ridge and advances sweepU
                        var telemetryPushes = 0;
                        window.HUD_R.unshift = function() {
                            telemetryPushes++;
                            return origUnshift.apply(this, arguments);
                        };
                        simNow += 2000;
                        simMono += 2000;
                        window.updateHudScope(emitters);
                        window.hudScopeLoop();
                        var afterTelemetrySweepU = sweepUFromX(lastSweepX);
                        var slicesBeforeHover = window.HUD_R.map(function(row) {
                            return Array.prototype.slice.call(row, 45, 52);
                        });

                        // Trigger 8 hover transitions while advancing time -> 0 HUD_R pushes, stationary sweepU
                        var hoverPushes = 0;
                        window.HUD_R.unshift = function() {
                            hoverPushes++;
                            return origUnshift.apply(this, arguments);
                        };
                        var hoverSweepUs = [];
                        for (var h = 0; h < 8; h++) {
                            simNow += 500;
                            simMono += 500;
                            window.HUD_HOVER = (h % 2 === 0) ? "wifi:a" : null;
                            window.scheduleHudScope();
                            window.hudScopeLoop();
                            hoverSweepUs.push(sweepUFromX(lastSweepX));
                        }
                        var slicesAfterHover = window.HUD_R.map(function(row) {
                            return Array.prototype.slice.call(row, 45, 52);
                        });

                        return {
                            patrolSweepU: patrolSweepU,
                            sleepNowBeforeSwitch: sleepNowBeforeSwitch,
                            sleepNowAfterSwitch: sleepNowAfterSwitch,
                            afterSwitchSweepU: afterSwitchSweepU,
                            switchPushes: switchPushes,
                            telemetryPushes: telemetryPushes,
                            afterTelemetrySweepU: afterTelemetrySweepU,
                            hoverPushes: hoverPushes,
                            hoverSweepUs: hoverSweepUs,
                            slicesIdentical: JSON.stringify(slicesBeforeHover) === JSON.stringify(slicesAfterHover)
                        };
                    } finally {
                        CanvasRenderingContext2D.prototype.moveTo = origMoveTo;
                        window.HUD_R.unshift = origUnshift;
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreater(res["sleepNowBeforeSwitch"], 0)
            self.assertAlmostEqual(res["sleepNowAfterSwitch"], res["sleepNowBeforeSwitch"], delta=1e-6)
            self.assertAlmostEqual(res["afterSwitchSweepU"], res["patrolSweepU"], delta=1e-4)
            self.assertEqual(res["switchPushes"], 0)
            self.assertEqual(res["telemetryPushes"], 1)
            self.assertNotAlmostEqual(res["afterTelemetrySweepU"], res["afterSwitchSweepU"], places=3)
            self.assertEqual(res["hoverPushes"], 0)
            self.assertTrue(res["slicesIdentical"])
            for su in res["hoverSweepUs"]:
                self.assertAlmostEqual(su, res["afterTelemetrySweepU"], delta=1e-5)
        finally:
            ctx.close()

    def test_backward_date_now_jump_does_not_stall_monotonic_scope_timing(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var origUnshift = window.HUD_R.unshift;
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origMoveTo = CanvasRenderingContext2D.prototype.moveTo;
                    var simWall = 1766600000000;
                    var simMono = 50000;
                    Date.now = function() { return simWall; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };
                    try {
                        window.applyScene("patrol");
                        window.resetHudScopeHistory();
                        window.IS_CACHED = false;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.lastMsg = simWall;
                        window.HUD_CONS = [];
                        window.HUD_LAST_TS = 0;
                        window.HUD_RIDGE_ACC = 0;
                        window.HUD_WF_TS = simMono;
                        window.hudScopeLoop();
                        window.HUD_WF_TS = simMono;

                        for (var b = 0; b < window.HUD_BINS; b++) {
                            window.HUD_PK[b] = 80.0;
                        }
                        var wfCanvas = window.HUD_WF;
                        var scopeC = document.getElementById("hudScopeC");
                        var ridgeShifts = 0;
                        var wfRows = 0;
                        var sweepXs = [];

                        window.HUD_R.unshift = function() {
                            ridgeShifts++;
                            return origUnshift.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                            if (this.canvas === wfCanvas && x === 0 && y === 0 && w === wfCanvas.width && this.fillStyle === "#000000") {
                                wfRows += h;
                            }
                            return origFillRect.apply(this, arguments);
                        };
                        CanvasRenderingContext2D.prototype.moveTo = function(mx, my) {
                            if (this.canvas === scopeC && my === 25) {
                                sweepXs.push(mx - 0.5);
                            }
                            return origMoveTo.call(this, mx, my);
                        };

                        // Jump wall-clock Date.now() backward by 60 seconds while performance.now() advances 1.0s
                        simWall -= 60000;
                        window.lastMsg = simWall;
                        for (var f = 0; f < 20; f++) {
                            simWall += 50;
                            simMono += 50;
                            window.lastMsg = simWall;
                            window.hudScopeLoop();
                        }

                        return {
                            pkDecay: 80.0 - window.HUD_PK[0],
                            ridgeShifts: ridgeShifts,
                            wfRows: wfRows,
                            firstSweepX: sweepXs[0],
                            lastSweepX: sweepXs[sweepXs.length - 1]
                        };
                    } finally {
                        CanvasRenderingContext2D.prototype.moveTo = origMoveTo;
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        window.HUD_R.unshift = origUnshift;
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertAlmostEqual(res["pkDecay"], 4.8, delta=0.1)
            self.assertTrue(14 <= res["ridgeShifts"] <= 16, f"Expected ~15 ridge shifts, got {res['ridgeShifts']}")
            self.assertGreater(res["wfRows"], 0)
            self.assertNotAlmostEqual(res["firstSweepX"], res["lastSweepX"], places=2)
        finally:
            ctx.close()

    def test_short_view_switch_absence_decays_peaks_and_flushes_ridges(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var simNow = 1766700000000;
                    var simMono = 30000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };
                    function wfCountLit(yStartPx, yEndPx) {
                        var wf = window.HUD_WF;
                        if (!wf) return -1;
                        var wctx = wf.getContext("2d");
                        var y0 = Math.max(0, Math.min(wf.height, yStartPx));
                        var y1 = Math.max(y0, Math.min(wf.height, yEndPx));
                        if (y1 <= y0) return 0;
                        var data = wctx.getImageData(0, y0, wf.width, y1 - y0).data;
                        var lit = 0;
                        for (var p = 0; p < data.length; p += 4) {
                            if (data[p] > 10 || data[p + 1] > 10 || data[p + 2] > 10) lit++;
                        }
                        return lit;
                    }
                    try {
                        window.applyScene("patrol");
                        window.IS_CACHED = false;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.lastMsg = simNow;
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.HUD_RAF = 0;

                        var bandAEmitter = { skey: "lte:a", id: "LTE_B12", type: "LTE CELL", mhz: 739, sig: -30 };
                        var liveEmitters = [
                            { skey: "wifi:b", id: "LIVE_2G", type: "WIFI", mhz: 2437, sig: -40 },
                            { skey: "wifi:c", id: "LIVE_5G", type: "WIFI", mhz: 5240, sig: -45 }
                        ];
                        var binA = window.hudMapBin(739, "LTE CELL");
                        var binB = window.hudMapBin(2437, "WIFI");

                        // Saturate HUD_PK, all 8 HUD_R slices, and paint live HUD_WF rows
                        window.updateHudScope([bandAEmitter].concat(liveEmitters));
                        for (var f = 0; f < 10; f++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var pkABefore = window.HUD_PK[binA];
                        var pkBBefore = window.HUD_PK[binB];
                        var wfLogH = window.HUD_WF._logH || window.HUD_WF.height;
                        var wfDpr = (typeof window.HUD_WF._dpr === "number" && window.HUD_WF._dpr > 0) ? window.HUD_WF._dpr : 1;
                        var expectedGapPx2s = Math.min(window.HUD_WF.height, Math.round(Math.min(wfLogH, Math.floor(2000 / (10000 / wfLogH))) * wfDpr));
                        var wfLitBefore2s = wfCountLit(0, window.HUD_WF.height);

                        // Leave HUD via setView for 2000ms while Band A emitter vanishes
                        window.setView("wifi");
                        var lastTsOffTab = window.HUD_LAST_TS;
                        var absentTsOffTab = window.HUD_ABSENT_TS;
                        simNow += 2000;
                        simMono += 2000;
                        window.lastMsg = simNow;
                        window.updateHudScope(liveEmitters);
                        window.setView("hud");
                        window.hudScopeLoop();

                        var pkAAfter2s = window.HUD_PK[binA];
                        var pkBAfter2s = window.HUD_PK[binB];
                        var backSlicesMax2s = 0;
                        for (var r = 1; r < window.HUD_R.length; r++) {
                            for (var b = 0; b < window.HUD_R[r].length; b++) {
                                if (window.HUD_R[r][b] > backSlicesMax2s) backSlicesMax2s = window.HUD_R[r][b];
                            }
                        }
                        var frontSliceMaxB = window.HUD_R[0][binB];
                        var wfTopGapLit2s = wfCountLit(0, expectedGapPx2s);
                        var wfShiftedBelowGapLit2s = wfCountLit(expectedGapPx2s, window.HUD_WF.height);
                        var wfTsAfter2sMatched = (window.HUD_WF_TS === simMono);

                        // Also verify partial ridge flush for a brief 200ms absence (3 slices flushed)
                        window.updateHudScope([bandAEmitter].concat(liveEmitters));
                        for (var f2 = 0; f2 < 10; f2++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        window.setView("alerts");
                        simNow += 200;
                        simMono += 200;
                        window.lastMsg = simNow;
                        window.updateHudScope(liveEmitters);
                        window.setView("hud");
                        window.hudScopeLoop();
                        var flushedSliceMax = Math.max(
                            window.HUD_R[1][binA],
                            window.HUD_R[2][binA],
                            window.HUD_R[3][binA]
                        );
                        var olderSliceVal = window.HUD_R[4][binA];

                        // Verify wfFrozen (paused Time Machine) skips gap shifting on short 2000ms absence
                        window.resetHudScopeHistory();
                        window.updateHudScope([bandAEmitter].concat(liveEmitters));
                        for (var f3 = 0; f3 < 6; f3++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var wfFrozenBeforeTopLit = wfCountLit(0, expectedGapPx2s);
                        window.TM.on = true;
                        window.TM.play = false;
                        window.setView("wifi");
                        simNow += 2000;
                        simMono += 2000;
                        window.lastMsg = simNow;
                        window.setView("hud");
                        window.hudScopeLoop();
                        var wfFrozenAfterTopLit = wfCountLit(0, expectedGapPx2s);
                        window.TM.on = false;
                        window.TM.play = false;

                        return {
                            pkABefore: pkABefore,
                            pkBBefore: pkBBefore,
                            lastTsOffTab: lastTsOffTab,
                            absentTsOffTab: absentTsOffTab,
                            pkAAfter2s: pkAAfter2s,
                            pkBAfter2s: pkBAfter2s,
                            backSlicesMax2s: backSlicesMax2s,
                            frontSliceMaxB: frontSliceMaxB,
                            flushedSliceMax: flushedSliceMax,
                            olderSliceVal: olderSliceVal,
                            expectedGapPx2s: expectedGapPx2s,
                            wfLitBefore2s: wfLitBefore2s,
                            wfTopGapLit2s: wfTopGapLit2s,
                            wfShiftedBelowGapLit2s: wfShiftedBelowGapLit2s,
                            wfTsAfter2sMatched: wfTsAfter2sMatched,
                            wfFrozenBeforeTopLit: wfFrozenBeforeTopLit,
                            wfFrozenAfterTopLit: wfFrozenAfterTopLit
                        };
                    } finally {
                        window.TM.on = false;
                        window.TM.play = false;
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["lastTsOffTab"], 0)
            self.assertGreater(res["absentTsOffTab"], 0)
            # 2000ms absence decays Band A peak by 4.8 * 2.0 = 9.6 units
            self.assertAlmostEqual(res["pkABefore"] - res["pkAAfter2s"], 9.6, delta=0.1)
            # Live Band B carrier remains clamped to live amplitude
            self.assertAlmostEqual(res["pkBAfter2s"], res["pkBBefore"], delta=0.1)
            # All 7 background terrain slices are flushed to 0; live slice HUD_R[0] has Band B
            self.assertEqual(res["backSlicesMax2s"], 0.0)
            self.assertGreater(res["frontSliceMaxB"], 50.0)
            # 2000ms absence inserts proportional black gap rows at top of HUD_WF while shifting older rows down
            self.assertGreater(res["expectedGapPx2s"], 0)
            self.assertGreater(res["wfLitBefore2s"], 0)
            self.assertEqual(res["wfTopGapLit2s"], 0)
            self.assertEqual(res["wfShiftedBelowGapLit2s"], res["wfLitBefore2s"])
            self.assertTrue(res["wfTsAfter2sMatched"])
            # Brief 200ms absence flushes 3 slices (HUD_R[1..3] == 0) while preserving older pre-absence slice
            self.assertEqual(res["flushedSliceMax"], 0.0)
            self.assertGreater(res["olderSliceVal"], 50.0)
            # Paused Time Machine (wfFrozen) preserves HUD_WF top pixels without shifting a black gap
            self.assertGreater(res["wfFrozenBeforeTopLit"], 0)
            self.assertEqual(res["wfFrozenAfterTopLit"], res["wfFrozenBeforeTopLit"])
        finally:
            ctx.close()

    def test_stale_absence_over_5000ms_and_rollback_reset_history(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var simNow = 1766800000000;
                    var simMono = 40000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };
                    function wfCountAllLit() {
                        var wf = window.HUD_WF;
                        if (!wf) return -1;
                        var wctx = wf.getContext("2d");
                        var data = wctx.getImageData(0, 0, wf.width, wf.height).data;
                        var lit = 0;
                        for (var p = 0; p < data.length; p += 4) {
                            if (data[p] > 10 || data[p + 1] > 10 || data[p + 2] > 10) lit++;
                        }
                        return lit;
                    }
                    try {
                        var vanished = { skey: "lte:v", id: "VANISHED", type: "LTE CELL", mhz: 739, sig: -15 };
                        var live = { skey: "wifi:l", id: "LIVE_2G", type: "WIFI", mhz: 2437, sig: -42 };
                        var binV = window.hudMapBin(739, "LTE CELL");
                        var binL = window.hudMapBin(2437, "WIFI");

                        // 1) Active mode: 6000ms absence (> 5000ms threshold) triggers full reset including HUD_WF
                        window.applyScene("patrol");
                        window.IS_CACHED = false;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.lastMsg = simNow;
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.updateHudScope([vanished, live]);
                        for (var f = 0; f < 10; f++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var activeWfLitBefore = wfCountAllLit();
                        window.setView("wifi");
                        simNow += 6000;
                        simMono += 6000;
                        window.lastMsg = simNow;
                        window.updateHudScope([live]);
                        window.setView("hud");
                        window.hudScopeLoop();
                        var activeVanishedPk = window.HUD_PK[binV];
                        var activeLivePk = window.HUD_PK[binL];
                        var activeBackMax = 0;
                        for (var r = 1; r < window.HUD_R.length; r++) {
                            if (window.HUD_R[r][binV] > activeBackMax) activeBackMax = window.HUD_R[r][binV];
                        }
                        var activeWfLitAfter = wfCountAllLit();

                        // 2) Sleep mode: 6000ms absence resets history + HUD_WF and keeps single-frame throttling (HUD_RAF === 0)
                        window.applyScene("sleep");
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.HUD_RAF = 0;
                        simNow += 300;
                        simMono += 300;
                        window.lastMsg = simNow;
                        window.updateHudScope([vanished]);
                        window.hudScopeLoop();
                        var sleepWfLitBefore = wfCountAllLit();
                        window.setView("alerts");
                        simNow += 6000;
                        simMono += 6000;
                        window.lastMsg = simNow;
                        window.updateHudScope([]);
                        window.setView("hud");
                        window.hudScopeLoop();
                        var sleepVanishedPk = window.HUD_PK[binV];
                        var sleepBackMax = 0;
                        for (var r2 = 1; r2 < window.HUD_R.length; r2++) {
                            if (window.HUD_R[r2][binV] > sleepBackMax) sleepBackMax = window.HUD_R[r2][binV];
                        }
                        var sleepRafAfterResume = window.HUD_RAF;
                        var sleepWfLitAfter = wfCountAllLit();

                        // 3) Monotonic rollback (absentMs < 0) triggers full reset including HUD_WF
                        window.applyScene("patrol");
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.updateHudScope([vanished]);
                        for (var f3 = 0; f3 < 6; f3++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var rollbackWfLitBefore = wfCountAllLit();
                        window.setView("wifi");
                        simMono -= 500;
                        window.updateHudScope([]);
                        window.setView("hud");
                        window.hudScopeLoop();
                        var rollbackVanishedPk = window.HUD_PK[binV];
                        var rollbackBackMax = 0;
                        for (var r3 = 1; r3 < window.HUD_R.length; r3++) {
                            if (window.HUD_R[r3][binV] > rollbackBackMax) rollbackBackMax = window.HUD_R[r3][binV];
                        }
                        var rollbackWfLitAfter = wfCountAllLit();

                        return {
                            activeVanishedPk: activeVanishedPk,
                            activeLivePk: activeLivePk,
                            activeBackMax: activeBackMax,
                            activeWfLitBefore: activeWfLitBefore,
                            activeWfLitAfter: activeWfLitAfter,
                            sleepVanishedPk: sleepVanishedPk,
                            sleepBackMax: sleepBackMax,
                            sleepRafAfterResume: sleepRafAfterResume,
                            sleepWfLitBefore: sleepWfLitBefore,
                            sleepWfLitAfter: sleepWfLitAfter,
                            rollbackVanishedPk: rollbackVanishedPk,
                            rollbackBackMax: rollbackBackMax,
                            rollbackWfLitBefore: rollbackWfLitBefore,
                            rollbackWfLitAfter: rollbackWfLitAfter
                        };
                    } finally {
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertLess(res["activeVanishedPk"], 3.8)
            self.assertGreater(res["activeLivePk"], 60.0)
            self.assertEqual(res["activeBackMax"], 0.0)
            self.assertGreater(res["activeWfLitBefore"], 0)
            self.assertEqual(res["activeWfLitAfter"], 0)
            self.assertLess(res["sleepVanishedPk"], 3.8)
            self.assertEqual(res["sleepBackMax"], 0.0)
            self.assertEqual(res["sleepRafAfterResume"], 0)
            self.assertGreater(res["sleepWfLitBefore"], 0)
            self.assertEqual(res["sleepWfLitAfter"], 0)
            self.assertLess(res["rollbackVanishedPk"], 3.8)
            self.assertEqual(res["rollbackBackMax"], 0.0)
            self.assertGreater(res["rollbackWfLitBefore"], 0)
            self.assertEqual(res["rollbackWfLitAfter"], 0)
        finally:
            ctx.close()

    def test_visibilitychange_hidden_absence_resets_history_and_preserves_absent_ts(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var hiddenFlag = false;
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return hiddenFlag; }
                    });
                    var simNow = 1766900000000;
                    var simMono = 50000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };
                    function wfCountAllLit() {
                        var wf = window.HUD_WF;
                        if (!wf) return -1;
                        var wctx = wf.getContext("2d");
                        var data = wctx.getImageData(0, 0, wf.width, wf.height).data;
                        var lit = 0;
                        for (var p = 0; p < data.length; p += 4) {
                            if (data[p] > 10 || data[p + 1] > 10 || data[p + 2] > 10) lit++;
                        }
                        return lit;
                    }
                    try {
                        var vanished = { skey: "wifi:hid", id: "HIDDEN_VANISHED", type: "WIFI", mhz: 2437, sig: -18 };
                        var binH = window.hudMapBin(2437, "WIFI");

                        // 1) Short 1000ms screen hide via visibilitychange must still fully reset HUD_PK, HUD_R, and HUD_WF
                        window.applyScene("patrol");
                        window.IS_CACHED = false;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.lastMsg = simNow;
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.updateHudScope([vanished]);
                        for (var f = 0; f < 10; f++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var wfLitBeforeShortHide = wfCountAllLit();
                        hiddenFlag = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        var lastTsWhileHidden = window.HUD_LAST_TS;
                        var absentHiddenFlag = window.HUD_ABSENT_HIDDEN;
                        simNow += 1000;
                        simMono += 1000;
                        window.lastMsg = simNow;
                        window.updateHudScope([]);
                        hiddenFlag = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.hudScopeLoop();
                        var pkAfterShortHide = window.HUD_PK[binH];
                        var backMaxAfterShortHide = 0;
                        for (var r = 1; r < window.HUD_R.length; r++) {
                            if (window.HUD_R[r][binH] > backMaxAfterShortHide) backMaxAfterShortHide = window.HUD_R[r][binH];
                        }
                        var wfLitAfterShortHide = wfCountAllLit();

                        // 2) Leaving HUD via setView then locking screen preserves initial HUD_ABSENT_TS, marks hidden, and clears HUD_WF
                        window.updateHudScope([vanished]);
                        for (var f2 = 0; f2 < 6; f2++) {
                            simNow += 70;
                            simMono += 70;
                            window.lastMsg = simNow;
                            window.hudScopeLoop();
                        }
                        var wfLitBeforeCombined = wfCountAllLit();
                        var leaveTs = simMono;
                        window.setView("wifi");
                        simNow += 1000;
                        simMono += 1000;
                        hiddenFlag = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        var preservedTs = window.HUD_ABSENT_TS;
                        var markedHidden = window.HUD_ABSENT_HIDDEN;
                        simNow += 500;
                        simMono += 500;
                        window.lastMsg = simNow;
                        hiddenFlag = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.updateHudScope([]);
                        window.setView("hud");
                        window.hudScopeLoop();
                        var pkAfterCombined = window.HUD_PK[binH];
                        var wfLitAfterCombined = wfCountAllLit();

                        return {
                            lastTsWhileHidden: lastTsWhileHidden,
                            absentHiddenFlag: absentHiddenFlag,
                            pkAfterShortHide: pkAfterShortHide,
                            backMaxAfterShortHide: backMaxAfterShortHide,
                            wfLitBeforeShortHide: wfLitBeforeShortHide,
                            wfLitAfterShortHide: wfLitAfterShortHide,
                            leaveTs: leaveTs,
                            preservedTs: preservedTs,
                            markedHidden: markedHidden,
                            pkAfterCombined: pkAfterCombined,
                            wfLitBeforeCombined: wfLitBeforeCombined,
                            wfLitAfterCombined: wfLitAfterCombined
                        };
                    } finally {
                        delete document.hidden;
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(res["lastTsWhileHidden"], 0)
            self.assertTrue(res["absentHiddenFlag"])
            self.assertLess(res["pkAfterShortHide"], 3.8)
            self.assertEqual(res["backMaxAfterShortHide"], 0.0)
            self.assertGreater(res["wfLitBeforeShortHide"], 0)
            self.assertEqual(res["wfLitAfterShortHide"], 0)
            self.assertEqual(res["preservedTs"], res["leaveTs"])
            self.assertTrue(res["markedHidden"])
            self.assertLess(res["pkAfterCombined"], 3.8)
            self.assertGreater(res["wfLitBeforeCombined"], 0)
            self.assertEqual(res["wfLitAfterCombined"], 0)
        finally:
            ctx.close()

    def test_sleep_absence_returns_seed_top_waterfall_row_and_keep_raf_stopped(self):
        ctx, page, errors = self._open_hud_page(1280, 800)
        try:
            res = page.evaluate(
                """() => {
                    var origDateNow = Date.now;
                    var origPerfNow = performance.now;
                    var origRAF = window.requestAnimationFrame;
                    var origHiddenDesc = Object.getOwnPropertyDescriptor(Document.prototype, "hidden")
                        || Object.getOwnPropertyDescriptor(document, "hidden");
                    var hiddenFlag = false;
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return hiddenFlag; }
                    });
                    var simNow = 1766950000000;
                    var simMono = 70000;
                    Date.now = function() { return simNow; };
                    performance.now = function() { return simMono; };
                    window.requestAnimationFrame = function() { return 0; };

                    function wfCountLit(fromY, toY) {
                        var wf = window.HUD_WF;
                        if (!wf) return -1;
                        var y0 = Math.max(0, fromY);
                        var y1 = Math.min(wf.height, toY);
                        if (y1 <= y0) return 0;
                        var wctx = wf.getContext("2d");
                        var data = wctx.getImageData(0, y0, wf.width, y1 - y0).data;
                        var lit = 0;
                        for (var p = 0; p < data.length; p += 4) {
                            if (data[p] > 10 || data[p + 1] > 10 || data[p + 2] > 10) lit++;
                        }
                        return lit;
                    }

                    try {
                        var live = { skey: "wifi:sleep_live", id: "SLEEP_LIVE", type: "WIFI", mhz: 2437, sig: -42 };
                        window.applyScene("sleep");
                        window.IS_CACHED = false;
                        window.TM.on = false;
                        window.TM.play = false;
                        window.lastMsg = simNow;
                        window.resetHudScopeHistory();
                        window.HUD_LAST_TS = 0;
                        window.HUD_RAF = 0;
                        window.updateHudScope([live]);
                        simNow += 1000;
                        simMono += 1000;
                        window.lastMsg = simNow;
                        window.hudScopeLoop();

                        var wf = window.HUD_WF;
                        var wfDpr = (typeof wf._dpr === "number" && wf._dpr > 0) ? wf._dpr : 1;
                        var WH = wf._logH || wf.height;
                        var row0Px = Math.round(1 * wfDpr);
                        var gapPx1500 = Math.min(wf.height, Math.round(Math.min(WH, Math.floor(1500 / (10000 / WH))) * wfDpr));

                        // 1) SLEEP 1500ms short absence return: row 0 seeded, gap below black, HUD_RAF === 0
                        window.setView("wifi");
                        simNow += 1500;
                        simMono += 1500;
                        window.lastMsg = simNow;
                        window.setView("hud");
                        window.hudScopeLoop();
                        var shortRow0Lit = wfCountLit(0, row0Px);
                        var shortGapBelowLit = wfCountLit(row0Px, gapPx1500);
                        var shortRaf = window.HUD_RAF;

                        // 2) SLEEP 5300ms long absence return: row 0 seeded, rows below black, HUD_RAF === 0
                        window.setView("alerts");
                        simNow += 5300;
                        simMono += 5300;
                        window.lastMsg = simNow;
                        window.setView("hud");
                        window.hudScopeLoop();
                        var longRow0Lit = wfCountLit(0, row0Px);
                        var longBelowLit = wfCountLit(row0Px, wf.height);
                        var longRaf = window.HUD_RAF;

                        // 3) SLEEP hidden-tab return: row 0 seeded, rows below black, HUD_RAF === 0
                        hiddenFlag = true;
                        document.dispatchEvent(new Event("visibilitychange"));
                        simNow += 1500;
                        simMono += 1500;
                        window.lastMsg = simNow;
                        hiddenFlag = false;
                        document.dispatchEvent(new Event("visibilitychange"));
                        window.hudScopeLoop();
                        var hiddenRow0Lit = wfCountLit(0, row0Px);
                        var hiddenBelowLit = wfCountLit(row0Px, wf.height);
                        var hiddenRaf = window.HUD_RAF;

                        return {
                            shortRow0Lit: shortRow0Lit,
                            shortGapBelowLit: shortGapBelowLit,
                            shortRaf: shortRaf,
                            longRow0Lit: longRow0Lit,
                            longBelowLit: longBelowLit,
                            longRaf: longRaf,
                            hiddenRow0Lit: hiddenRow0Lit,
                            hiddenBelowLit: hiddenBelowLit,
                            hiddenRaf: hiddenRaf
                        };
                    } finally {
                        if (origHiddenDesc) {
                            Object.defineProperty(document, "hidden", origHiddenDesc);
                        } else {
                            delete document.hidden;
                        }
                        window.requestAnimationFrame = origRAF;
                        performance.now = origPerfNow;
                        Date.now = origDateNow;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreater(res["shortRow0Lit"], 0)
            self.assertEqual(res["shortGapBelowLit"], 0)
            self.assertEqual(res["shortRaf"], 0)
            self.assertGreater(res["longRow0Lit"], 0)
            self.assertEqual(res["longBelowLit"], 0)
            self.assertEqual(res["longRaf"], 0)
            self.assertGreater(res["hiddenRow0Lit"], 0)
            self.assertEqual(res["hiddenBelowLit"], 0)
            self.assertEqual(res["hiddenRaf"], 0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
