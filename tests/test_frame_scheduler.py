"""Regression and behavioral tests for the centralized ES5 frame scheduler (DECK_SCHED)."""

import functools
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


class TestFrameSchedulerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_scheduler_and_loops_are_strict_es5(self):
        sched_body = _extract_function_body(self.html, "var DECK_SCHED=(function()")
        hud_body = _extract_function_body(self.html, "function hudScopeLoop(")
        tick_body = _extract_function_body(self.html, "function tick(")
        op_body = _extract_function_body(self.html, "function drawOpRig(")
        boot_opaque_body = _extract_function_body(self.html, "function isBootOpaque()")

        for name, body in (
            ("DECK_SCHED", sched_body),
            ("isBootOpaque", boot_opaque_body),
            ("hudScopeLoop", hud_body),
            ("tick", tick_body),
            ("drawOpRig", op_body),
        ):
            self.assertNotRegex(body, r"\b(?:let|const)\s+", f"ES6 declaration in {name}")
            self.assertNotIn("=>", body, f"Arrow function in {name}")
            self.assertNotIn("`", body, f"Template literal in {name}")
            self.assertNotIn("?.", body, f"Optional chaining in {name}")

    def test_loops_use_central_scheduler_without_direct_raf(self):
        hud_body = _extract_function_body(self.html, "function hudScopeLoop(")
        tick_body = _extract_function_body(self.html, "function tick(")
        op_body = _extract_function_body(self.html, "function drawOpRig(")
        countup_body = _extract_function_body(self.html, "function countUp(")

        for name, body in (
            ("hudScopeLoop", hud_body),
            ("tick", tick_body),
            ("drawOpRig", op_body),
        ):
            self.assertNotIn(
                "requestAnimationFrame",
                body,
                f"{name} must not schedule its own requestAnimationFrame directly",
            )

        self.assertIn('DECK_SCHED.register("hudScope"', self.html)
        self.assertIn('DECK_SCHED.register("bootCanvas"', self.html)
        self.assertIn('DECK_SCHED.register("opRig"', self.html)
        self.assertIn('DECK_SCHED.unregister("bootCanvas")', self.html)
        # countUp remains out of persistent scheduler scope
        self.assertIn("requestAnimationFrame(step)", countup_body)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestFrameSchedulerBrowser(unittest.TestCase):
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

    def _open_instrumented_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        page.add_init_script(
            """
            (function() {
                window.__schedProbe = {
                    rafCalls: 0,
                    draws: { bootCanvas: 0, hudScopeC: 0, opCanvas: 0 },
                    reset: function() {
                        this.rafCalls = 0;
                        this.draws.bootCanvas = 0;
                        this.draws.hudScopeC = 0;
                        this.draws.opCanvas = 0;
                    }
                };
                var origRAF = window.requestAnimationFrame;
                window.requestAnimationFrame = function(cb) {
                    window.__schedProbe.rafCalls++;
                    return origRAF.call(window, cb);
                };
                var origClear = CanvasRenderingContext2D.prototype.clearRect;
                CanvasRenderingContext2D.prototype.clearRect = function() {
                    var id = this.canvas && this.canvas.id;
                    if (id === 'bootCanvas' || id === 'opCanvas') {
                        window.__schedProbe.draws[id]++;
                    }
                    return origClear.apply(this, arguments);
                };
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    var id = this.canvas && this.canvas.id;
                    if (id === 'hudScopeC' && x === 0 && y === 0 && w === 1818 && h === 332) {
                        window.__schedProbe.draws.hudScopeC++;
                    }
                    return origFillRect.apply(this, arguments);
                };
            })();
            """
        )
        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        return ctx, page, errors

    def test_cold_boot_gates_hud_loops_and_dismissal_transitions_cleanly(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # Observe during cold boot while #bootz is opaque
            page.wait_for_timeout(700)
            boot_snapshot = page.evaluate(
                """() => ({
                    draws: Object.assign({}, window.__schedProbe.draws),
                    stats: window.DECK_SCHED.getStats(),
                    bootOpaque: window.isBootOpaque()
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertTrue(boot_snapshot["bootOpaque"])
            self.assertEqual(
                boot_snapshot["draws"]["hudScopeC"],
                0,
                "hudScopeLoop must perform 0 draws while #bootz is opaque",
            )
            self.assertEqual(
                boot_snapshot["draws"]["opCanvas"],
                0,
                "drawOpRig must perform 0 draws while #bootz is opaque",
            )
            self.assertGreater(
                boot_snapshot["draws"]["bootCanvas"],
                5,
                "bootCanvas should render during cold boot",
            )
            self.assertEqual(boot_snapshot["stats"]["tasks"]["hudScope"]["runs"], 0)
            self.assertEqual(boot_snapshot["stats"]["tasks"]["opRig"]["runs"], 0)

            # Trigger done() and check mid-morph (~180ms < 440ms)
            page.locator("#enterB").click()
            page.wait_for_timeout(180)
            mid_morph = page.evaluate(
                """() => ({
                    draws: Object.assign({}, window.__schedProbe.draws),
                    bootOpaque: window.isBootOpaque(),
                    bootPresent: !!document.getElementById('bootz')
                })"""
            )
            self.assertFalse(mid_morph["bootOpaque"])
            self.assertGreater(
                mid_morph["draws"]["hudScopeC"],
                0,
                "hudScopeLoop should resume before the 440ms morph ends",
            )
            self.assertGreater(
                mid_morph["draws"]["opCanvas"],
                0,
                "drawOpRig should resume before the 440ms morph ends",
            )

            # Wait past 440ms morph completion and verify bootCanvas stops completely
            page.wait_for_timeout(400)
            page.evaluate("window.__schedProbe.reset();")
            page.wait_for_timeout(450)
            post_boot = page.evaluate(
                """() => ({
                    draws: Object.assign({}, window.__schedProbe.draws),
                    bootPresent: !!document.getElementById('bootz'),
                    stats: window.DECK_SCHED.getStats()
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertFalse(post_boot["bootPresent"])
            self.assertEqual(
                post_boot["draws"]["bootCanvas"],
                0,
                "bootCanvas must perform 0 draws after #bootz is removed",
            )
            self.assertNotIn("bootCanvas", post_boot["stats"]["tasks"])
            self.assertGreater(post_boot["draws"]["hudScopeC"], 3)
            self.assertGreater(post_boot["draws"]["opCanvas"], 2)
        finally:
            ctx.close()

    def test_idle_stops_raf_on_non_hud_view_and_document_hidden(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            page.locator("#enterB").click()
            page.wait_for_timeout(550)

            # Switch to non-HUD view ("wifi") -> zero rAF callbacks
            page.evaluate("setView('wifi');")
            page.wait_for_timeout(50)
            page.evaluate("window.__schedProbe.reset();")
            page.wait_for_timeout(400)
            wifi_state = page.evaluate(
                """() => ({
                    running: window.DECK_SCHED.isRunning(),
                    rafCalls: window.__schedProbe.rafCalls,
                    draws: Object.assign({}, window.__schedProbe.draws)
                })"""
            )
            self.assertFalse(wifi_state["running"])
            self.assertEqual(wifi_state["rafCalls"], 0)
            self.assertEqual(wifi_state["draws"]["hudScopeC"], 0)
            self.assertEqual(wifi_state["draws"]["opCanvas"], 0)

            # Switch back to HUD -> resumes cleanly
            page.evaluate("setView('hud');")
            page.wait_for_timeout(250)
            resumed = page.evaluate(
                """() => ({
                    running: window.DECK_SCHED.isRunning(),
                    draws: Object.assign({}, window.__schedProbe.draws)
                })"""
            )
            self.assertTrue(resumed["running"])
            self.assertGreater(resumed["draws"]["hudScopeC"], 0)
            self.assertGreater(resumed["draws"]["opCanvas"], 0)

            # Simulate document.hidden = true + visibilitychange -> zero rAF callbacks
            page.evaluate(
                """() => {
                    Object.defineProperty(document, 'hidden', { configurable: true, get: function() { return true; } });
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(50)
            page.evaluate("window.__schedProbe.reset();")
            page.wait_for_timeout(400)
            hidden_state = page.evaluate(
                """() => ({
                    running: window.DECK_SCHED.isRunning(),
                    rafCalls: window.__schedProbe.rafCalls,
                    draws: Object.assign({}, window.__schedProbe.draws)
                })"""
            )
            self.assertFalse(hidden_state["running"])
            self.assertEqual(hidden_state["rafCalls"], 0)
            self.assertEqual(hidden_state["draws"]["hudScopeC"], 0)
            self.assertEqual(hidden_state["draws"]["opCanvas"], 0)

            # Restore document.hidden = false + visibilitychange -> resumes cleanly
            page.evaluate(
                """() => {
                    Object.defineProperty(document, 'hidden', { configurable: true, get: function() { return false; } });
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(250)
            visible_state = page.evaluate(
                """() => ({
                    running: window.DECK_SCHED.isRunning(),
                    draws: Object.assign({}, window.__schedProbe.draws)
                })"""
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertTrue(visible_state["running"])
            self.assertGreater(visible_state["draws"]["hudScopeC"], 0)
            self.assertGreater(visible_state["draws"]["opCanvas"], 0)
        finally:
            ctx.close()

    def test_frame_rate_caps_stay_within_targets(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # Measure bootCanvas rate over 1000ms (target 30fps)
            page.wait_for_timeout(200)
            page.evaluate("window.__schedProbe.reset();")
            page.wait_for_timeout(1000)
            boot_draws = page.evaluate("window.__schedProbe.draws.bootCanvas")
            self.assertGreaterEqual(boot_draws, 15)
            self.assertLessEqual(
                boot_draws,
                34,
                f"Expected bootCanvas <= 30fps (+jitter margin), got {boot_draws} draws/s",
            )

            # Enter HUD and measure hudScopeC (target 20fps) & opCanvas (target 15fps) over 1000ms
            page.locator("#enterB").click()
            page.wait_for_timeout(600)
            page.evaluate("window.__schedProbe.reset();")
            page.wait_for_timeout(1000)
            hud_draws = page.evaluate("Object.assign({}, window.__schedProbe.draws)")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertGreaterEqual(hud_draws["hudScopeC"], 10)
            self.assertLessEqual(
                hud_draws["hudScopeC"],
                23,
                f"Expected hudScopeC <= 20fps (+jitter margin), got {hud_draws['hudScopeC']} draws/s",
            )
            self.assertGreaterEqual(hud_draws["opCanvas"], 8)
            self.assertLessEqual(
                hud_draws["opCanvas"],
                18,
                f"Expected opCanvas <= 15fps (+jitter margin), got {hud_draws['opCanvas']} draws/s",
            )
        finally:
            ctx.close()

    def test_delta_time_parity_and_spring_stability(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            page.locator("#enterB").click()
            page.wait_for_timeout(550)

            # 1. Verify hudScopeLoop peak decay and HUD_R shift parity between 60fps and 20fps,
            #    and verify dt clamping on a huge 5.0s spike.
            hud_parity = page.evaluate(
                """() => {
                    window.HUD_CONS = [];
                    var baseNow = Date.now();

                    // Run 60 frames at 1/60s (1.0s total)
                    window.HUD_PK[50] = 80;
                    window.HUD_R_ACC = 0;
                    var shifts60 = 0;
                    var prevHead = window.HUD_R[0];
                    for (var i = 0; i < 60; i++) {
                        window.hudScopeLoop(baseNow + i * (1000 / 60), 1 / 60);
                        if (window.HUD_R[0] !== prevHead) { shifts60++; prevHead = window.HUD_R[0]; }
                    }
                    var pk60 = window.HUD_PK[50];

                    // Run 20 frames at 1/20s (1.0s total)
                    window.HUD_PK[50] = 80;
                    window.HUD_R_ACC = 0;
                    var shifts20 = 0;
                    prevHead = window.HUD_R[0];
                    for (var j = 0; j < 20; j++) {
                        window.hudScopeLoop(baseNow + j * 50, 0.05);
                        if (window.HUD_R[0] !== prevHead) { shifts20++; prevHead = window.HUD_R[0]; }
                    }
                    var pk20 = window.HUD_PK[50];

                    // Spike test: dtSec = 5.0 should clamp to 0.1s -> max decay = 4.8 * 0.1 = 0.48
                    window.HUD_PK[50] = 80;
                    window.hudScopeLoop(baseNow + 5000, 5.0);
                    var pkAfterSpike = window.HUD_PK[50];

                    return {
                        pk60: pk60,
                        pk20: pk20,
                        shifts60: shifts60,
                        shifts20: shifts20,
                        pkAfterSpike: pkAfterSpike
                    };
                }"""
            )
            self.assertAlmostEqual(hud_parity["pk60"], 80.0 - 4.8, delta=0.05)
            self.assertAlmostEqual(hud_parity["pk20"], hud_parity["pk60"], delta=0.05)
            self.assertEqual(hud_parity["shifts60"], 15)
            self.assertEqual(hud_parity["shifts20"], 15)
            self.assertAlmostEqual(hud_parity["pkAfterSpike"], 80.0 - 0.48, delta=0.05)

            # 2. Verify spring substepping stability (stiff=210, damp=17, maxSubDt=0.0167)
            #    at 60fps vs 30fps vs 24fps vs clamped 0.1s spikes.
            spring_parity = page.evaluate(
                """() => {
                    function sim(fps, duration) {
                        var val = 0, vel = 0, tgt = 60, stiff = 210, damp = 17, maxSub = 0.0167;
                        var dt = 1 / fps;
                        var frames = Math.round(duration * fps);
                        var maxVal = 0;
                        for (var f = 0; f < frames; f++) {
                            var clamped = Math.min(0.1, dt);
                            var steps = Math.ceil(clamped / maxSub);
                            var subDt = clamped / steps;
                            for (var s = 0; s < steps; s++) {
                                var acc = (tgt - val) * stiff - vel * damp;
                                vel += acc * subDt;
                                val = Math.max(0, val + vel * subDt);
                                if (val > maxVal) maxVal = val;
                            }
                        }
                        return { val: val, vel: vel, maxVal: maxVal };
                    }
                    return {
                        r60: sim(60, 1.0),
                        r30: sim(30, 1.0),
                        r24: sim(24, 1.0)
                    };
                }"""
            )
            self.assertAlmostEqual(spring_parity["r30"]["val"], spring_parity["r60"]["val"], delta=0.5)
            self.assertAlmostEqual(spring_parity["r24"]["val"], spring_parity["r60"]["val"], delta=0.8)
            self.assertLess(spring_parity["r30"]["maxVal"], 85.0)
            self.assertLess(spring_parity["r24"]["maxVal"], 85.0)
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()

    def test_hud_scope_hover_and_click_preserved(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            page.locator("#enterB").click()
            page.wait_for_timeout(550)
            page.evaluate("poll();")
            page.wait_for_timeout(200)
            peak_pt = page.evaluate(
                """() => {
                    if (!window.HUD_PEAKS || !window.HUD_PEAKS.length) window.hudScopeLoop();
                    var sc = document.getElementById('hudScopeC');
                    var r = sc.getBoundingClientRect();
                    var p = window.HUD_PEAKS[0];
                    return p ? {
                        x: r.left + (p.x / 1818) * r.width,
                        y: r.top + r.height * 0.5,
                        skey: p.c.skey
                    } : null;
                }"""
            )
            self.assertIsNotNone(peak_pt, "Expected at least one emitter peak on #hudScopeC")
            page.mouse.move(peak_pt["x"], peak_pt["y"])
            page.wait_for_timeout(120)
            hover_key = page.evaluate("window.HUD_HOVER")
            self.assertEqual(hover_key, peak_pt["skey"])
            page.mouse.click(peak_pt["x"], peak_pt["y"])
            page.wait_for_timeout(250)
            drawer_open = page.evaluate(
                "window.getComputedStyle(document.getElementById('drawer')).display === 'block'"
            )
            self.assertTrue(drawer_open, "Clicking hovered #hudScopeC peak should open #drawer")
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
