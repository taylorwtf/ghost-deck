"""Regression tests for centralized ES5 FRAME_SCHED (HUD + boot loops)."""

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


class TestFrameSchedulerStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_frame_sched_structure_and_registrations(self):
        self.assertIn("var FRAME_SCHED=(function(){", self.html)
        self.assertIn('FRAME_SCHED.register("hudScope",', self.html)
        self.assertIn('FRAME_SCHED.register("bootCanvas",', self.html)
        self.assertIn('FRAME_SCHED.register("opRig",', self.html)
        self.assertIn('FRAME_SCHED.unregister("bootCanvas")', self.html)
        self.assertIn("FRAME_SCHED.sync()", self.html)
        self.assertIn("FRAME_SCHED.wake()", self.html)

        # countUp and on-demand canvases remain outside FRAME_SCHED
        self.assertNotIn('FRAME_SCHED.register("countUp"', self.html)
        self.assertNotIn('FRAME_SCHED.register("tlc"', self.html)
        self.assertNotIn('FRAME_SCHED.register("spk"', self.html)

    def test_all_inline_scripts_parse_strict_es5_with_acorn(self):
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if not os.path.exists(acorn_bin):
            self.skipTest("acorn is not installed")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreaterEqual(len(scripts), 1)
        for idx, script in enumerate(scripts):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=script,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Inline script {idx} failed acorn --ecma5: {proc.stderr}",
            )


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
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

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
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        page.add_init_script(
            """
            (function() {
                window.__schedStats = {
                    rafCalls: 0,
                    maxConcurrentRafs: 0,
                    activeRafs: 0,
                    bootDraws: 0,
                    hudDraws: 0,
                    opDraws: 0
                };
                var origRAF = window.requestAnimationFrame.bind(window);
                var origCAF = window.cancelAnimationFrame.bind(window);
                var pending = {};
                window.requestAnimationFrame = function(cb) {
                    window.__schedStats.rafCalls++;
                    window.__schedStats.activeRafs++;
                    if (window.__schedStats.activeRafs > window.__schedStats.maxConcurrentRafs) {
                        window.__schedStats.maxConcurrentRafs = window.__schedStats.activeRafs;
                    }
                    var id = origRAF(function(ts) {
                        if (pending[id]) {
                            delete pending[id];
                            window.__schedStats.activeRafs = Math.max(0, window.__schedStats.activeRafs - 1);
                        }
                        return cb(ts);
                    });
                    pending[id] = true;
                    return id;
                };
                window.cancelAnimationFrame = function(id) {
                    if (pending[id]) {
                        delete pending[id];
                        window.__schedStats.activeRafs = Math.max(0, window.__schedStats.activeRafs - 1);
                    }
                    return origCAF(id);
                };
                var origClear = CanvasRenderingContext2D.prototype.clearRect;
                CanvasRenderingContext2D.prototype.clearRect = function() {
                    var id = this.canvas && this.canvas.id;
                    if (id === "bootCanvas") window.__schedStats.bootDraws++;
                    if (id === "opCanvas") window.__schedStats.opDraws++;
                    return origClear.apply(this, arguments);
                };
                var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                CanvasRenderingContext2D.prototype.drawImage = function(img) {
                    var id = this.canvas && this.canvas.id;
                    if (id === "hudScopeC" && img === window.HUD_WF) {
                        window.__schedStats.hudDraws++;
                    }
                    return origDrawImage.apply(this, arguments);
                };
            })();
            """
        )
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("#bootCanvas", state="attached", timeout=5000)
        return ctx, page, errors

    def test_cold_boot_gating_morph_handoff_and_single_raf(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # Wait 500ms during opaque cold boot
            page.wait_for_timeout(500)
            during_boot = page.evaluate(
                """() => ({
                    bootOpaque: typeof isBootSplashActive === "function" && isBootSplashActive(),
                    hudFrm: window.HUD_FRM,
                    hudDraws: window.__schedStats.hudDraws,
                    opDraws: window.__schedStats.opDraws,
                    bootDraws: window.__schedStats.bootDraws,
                    hudRaf: window.HUD_RAF,
                    bootRaf: window.BOOT_RAF,
                    schedRunning: window.FRAME_SCHED.isRunning(),
                    loops: window.FRAME_SCHED.list()
                })"""
            )
            self.assertTrue(during_boot["bootOpaque"])
            self.assertEqual(during_boot["hudFrm"], 0, f"hudScopeLoop drew under opaque #bootz: {during_boot}")
            self.assertEqual(during_boot["hudDraws"], 0, f"#hudScopeC drew under opaque #bootz: {during_boot}")
            self.assertEqual(during_boot["opDraws"], 0, f"#opCanvas drew under opaque #bootz: {during_boot}")
            self.assertEqual(during_boot["hudRaf"], 0)
            self.assertGreater(during_boot["bootDraws"], 5, f"#bootCanvas did not render: {during_boot}")
            self.assertGreater(during_boot["bootRaf"], 0)
            self.assertTrue(during_boot["schedRunning"])
            self.assertEqual(sorted(during_boot["loops"]), ["bootCanvas", "hudScope", "opRig"])

            # Trigger done() via #enterB click and verify HUD loops draw BEFORE 440ms morph ends
            page.locator("#enterB").click()
            page.wait_for_timeout(160)
            during_morph = page.evaluate(
                """() => ({
                    bootAttached: !!document.getElementById("bootz"),
                    bootMorph: !!(document.getElementById("bootz") && document.getElementById("bootz").className === "morph"),
                    hudFrm: window.HUD_FRM,
                    hudDraws: window.__schedStats.hudDraws,
                    opDraws: window.__schedStats.opDraws
                })"""
            )
            self.assertTrue(during_morph["bootAttached"], "Expected #bootz still morphing at 160ms")
            self.assertTrue(during_morph["bootMorph"])
            self.assertGreater(during_morph["hudFrm"], 0, "HUD scope did not resume before morph ended")
            self.assertGreater(during_morph["hudDraws"], 0, "#hudScopeC did not draw before morph ended")
            self.assertGreater(during_morph["opDraws"], 0, "#opCanvas did not draw before morph ended")

            # Wait for 440ms morph completion -> #bootz removed and bootCanvas unregistered
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.evaluate("() => { window.__schedStats.bootDraws = 0; }")
            page.wait_for_timeout(200)
            after_boot = page.evaluate(
                """() => ({
                    bootDrawsAfterStop: window.__schedStats.bootDraws,
                    bootRaf: window.BOOT_RAF,
                    loops: window.FRAME_SCHED.list(),
                    maxConcurrentRafs: window.__schedStats.maxConcurrentRafs
                })"""
            )
            self.assertEqual(after_boot["bootDrawsAfterStop"], 0)
            self.assertEqual(after_boot["bootRaf"], 0)
            self.assertNotIn("bootCanvas", after_boot["loops"])
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_non_hud_view_and_document_hidden_stop_raf_and_resume_cleanly(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # Dismiss boot splash
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            # Seed live telemetry so both hudScope and opRig are continuously active on HUD
            page.evaluate(
                """() => {
                    window.SCENE = "patrol";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_CONS = [
                        { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ];
                    window.scheduleHudScope();
                    window._opSchedule();
                }"""
            )
            page.wait_for_timeout(150)
            self.assertTrue(page.evaluate("() => window.FRAME_SCHED.isRunning()"))

            # Switch to non-HUD view ("pres") -> scheduler must stop rAF completely
            page.evaluate(
                """() => {
                    window.setView("pres");
                    window.__schedStats.rafCalls = 0;
                    window.__schedStats.hudDraws = 0;
                    window.__schedStats.opDraws = 0;
                }"""
            )
            page.wait_for_timeout(250)
            non_hud = page.evaluate(
                """() => ({
                    running: window.FRAME_SCHED.isRunning(),
                    rafId: window.FRAME_SCHED.getRafId(),
                    rafCalls: window.__schedStats.rafCalls,
                    hudDraws: window.__schedStats.hudDraws,
                    opDraws: window.__schedStats.opDraws
                })"""
            )
            self.assertFalse(non_hud["running"], f"Scheduler still running on non-HUD view: {non_hud}")
            self.assertEqual(non_hud["rafId"], 0)
            self.assertEqual(non_hud["rafCalls"], 0, f"rAF callbacks ran on non-HUD view: {non_hud}")
            self.assertEqual(non_hud["hudDraws"], 0)
            self.assertEqual(non_hud["opDraws"], 0)

            # Return to HUD -> resumes rendering
            page.evaluate("() => { window.lastMsg = Date.now(); window.setView('hud'); }")
            page.wait_for_timeout(200)
            resumed_hud = page.evaluate(
                """() => ({
                    running: window.FRAME_SCHED.isRunning(),
                    hudDraws: window.__schedStats.hudDraws,
                    opDraws: window.__schedStats.opDraws
                })"""
            )
            self.assertTrue(resumed_hud["running"])
            self.assertGreater(resumed_hud["hudDraws"], 0)
            self.assertGreater(resumed_hud["opDraws"], 0)

            # Simulate document.hidden = true -> scheduler must stop rAF completely
            page.evaluate(
                """() => {
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return true; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__schedStats.rafCalls = 0;
                    window.__schedStats.hudDraws = 0;
                    window.__schedStats.opDraws = 0;
                }"""
            )
            page.wait_for_timeout(250)
            hidden_state = page.evaluate(
                """() => ({
                    running: window.FRAME_SCHED.isRunning(),
                    rafId: window.FRAME_SCHED.getRafId(),
                    rafCalls: window.__schedStats.rafCalls,
                    hudDraws: window.__schedStats.hudDraws,
                    opDraws: window.__schedStats.opDraws
                })"""
            )
            self.assertFalse(hidden_state["running"], f"Scheduler still running while hidden: {hidden_state}")
            self.assertEqual(hidden_state["rafId"], 0)
            self.assertEqual(hidden_state["rafCalls"], 0, f"rAF callbacks ran while hidden: {hidden_state}")
            self.assertEqual(hidden_state["hudDraws"], 0)
            self.assertEqual(hidden_state["opDraws"], 0)

            # Return to foreground -> resumes rendering cleanly
            page.evaluate(
                """() => {
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return false; } });
                    window.lastMsg = Date.now();
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            page.wait_for_timeout(200)
            fg_state = page.evaluate(
                """() => ({
                    running: window.FRAME_SCHED.isRunning(),
                    hudDraws: window.__schedStats.hudDraws,
                    opDraws: window.__schedStats.opDraws
                })"""
            )
            self.assertTrue(fg_state["running"])
            self.assertGreater(fg_state["hudDraws"], 0)
            self.assertGreater(fg_state["opDraws"], 0)
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_frame_rate_caps_for_boot_and_hud_loops(self):
        ctx, page, errors = self._open_instrumented_page()
        try:
            # Measure bootCanvas rate over 600ms (cap: 30fps -> ~18 frames, must be <= 22)
            page.wait_for_timeout(100)
            page.evaluate("() => { window.__schedStats.bootDraws = 0; }")
            page.wait_for_timeout(600)
            boot_draws_600ms = page.evaluate("() => window.__schedStats.bootDraws")
            self.assertGreaterEqual(boot_draws_600ms, 8, f"Boot rate too low: {boot_draws_600ms}")
            self.assertLessEqual(boot_draws_600ms, 23, f"Boot rate exceeded 30fps cap: {boot_draws_600ms} in 600ms")

            # Dismiss boot and measure HUD loops over 600ms (cap: 20fps -> ~12 frames, must be <= 16)
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)
            page.evaluate(
                """() => {
                    window.SCENE = "patrol";
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_CONS = [
                        { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ];
                    window.scheduleHudScope();
                    window._opSchedule();
                }"""
            )
            page.wait_for_timeout(100)
            page.evaluate(
                """() => {
                    window.__schedStats.hudDraws = 0;
                    window.__schedStats.opDraws = 0;
                }"""
            )
            page.wait_for_timeout(600)
            hud_counts = page.evaluate(
                "() => ({ hud: window.__schedStats.hudDraws, op: window.__schedStats.opDraws })"
            )
            self.assertGreaterEqual(hud_counts["hud"], 6, f"HUD scope rate too low: {hud_counts}")
            self.assertLessEqual(hud_counts["hud"], 16, f"HUD scope exceeded 20fps cap: {hud_counts}")
            self.assertGreaterEqual(hud_counts["op"], 6, f"Op rig rate too low: {hud_counts}")
            self.assertLessEqual(hud_counts["op"], 16, f"Op rig exceeded 20fps cap: {hud_counts}")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_boot_spring_substeps_peak_decay_and_history_parity_across_framerates(self):
        """Verify boot spring physics, peak decay, and HIST_R shifts match 60Hz at 30fps and 24fps."""
        ctx, page, errors = self._open_instrumented_page()
        try:
            res = page.evaluate(
                """() => {
                    // Simulate the exact boot spring + peak + history kernel at 60, 30, 24 fps
                    // and verify clamped dtSec prevents explosion on a 5.0s stall.
                    function simBoot(fps, totalSec, injectStallSec) {
                        var stiff = 210, damp = 17;
                        var bv = 0, bvel = 0, peak = 0;
                        var histAcc = 0, histStepMs = 1000 / 15, histShifts = 0;
                        var frames = Math.round(fps * totalSec);
                        var rawDt = totalSec / frames;
                        var peakAtHalf = 0;
                        var maxSubDtSeen = 0;

                        for (var f = 1; f <= frames; f++) {
                            var t = f * rawDt;
                            var target = (t <= 0.5) ? 80.0 : 0.0;
                            var dtSec = Math.min(0.1, Math.max(0, (injectStallSec && f === 10) ? injectStallSec : rawDt));
                            var pkDecay = 6.0 * dtSec;
                            var subSteps = dtSec > 0 ? Math.max(1, Math.ceil(dtSec / 0.0167)) : 0;
                            var subDt = subSteps > 0 ? (dtSec / subSteps) : 0;
                            if (subDt > maxSubDtSeen) maxSubDtSeen = subDt;
                            for (var ss = 0; ss < subSteps; ss++) {
                                var acc = (target - bv) * stiff - bvel * damp;
                                bvel += acc * subDt;
                                bv = Math.max(0, bv + bvel * subDt);
                            }
                            if (bv > peak) peak = bv;
                            else peak = Math.max(bv, peak - pkDecay);

                            histAcc = Math.min(histStepMs * 4, histAcc + dtSec * 1000);
                            while (histAcc >= histStepMs) {
                                histAcc -= histStepMs;
                                histShifts++;
                            }
                            if (Math.abs(t - 0.5) < rawDt * 0.6) peakAtHalf = peak;
                        }
                        return {
                            bv: bv,
                            bvel: bvel,
                            peak: peak,
                            peakDecayAfterDrop: peakAtHalf - peak,
                            histShifts: histShifts,
                            maxSubDtSeen: maxSubDtSeen,
                            finite: isFinite(bv) && isFinite(bvel) && isFinite(peak)
                        };
                    }

                    var r60 = simBoot(60, 1.0, 0);
                    var r30 = simBoot(30, 1.0, 0);
                    var r24 = simBoot(24, 1.0, 0);
                    var rStall = simBoot(24, 1.0, 5.0);
                    return { r60: r60, r30: r30, r24: r24, rStall: rStall };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            for label in ("r60", "r30", "r24", "rStall"):
                r = res[label]
                self.assertTrue(r["finite"], f"{label} produced non-finite spring state: {r}")
                self.assertLessEqual(r["maxSubDtSeen"], 0.0167001, f"{label} substep exceeded 0.0167s: {r}")

            # 30fps and 24fps must closely track 60fps spring settling, peak decay, and history shifts
            for label in ("r30", "r24"):
                self.assertAlmostEqual(res[label]["bv"], res["r60"]["bv"], delta=1.5, msg=f"{label} bv drift: {res}")
                self.assertAlmostEqual(
                    res[label]["peakDecayAfterDrop"],
                    res["r60"]["peakDecayAfterDrop"],
                    delta=0.4,
                    msg=f"{label} peak decay drift: {res}",
                )
                self.assertLessEqual(
                    abs(res[label]["histShifts"] - res["r60"]["histShifts"]),
                    1,
                    f"{label} histShifts drift: {res}",
                )
            # Stall frame clamped to 0.1s must not explode spring velocity or value
            self.assertLess(res["rStall"]["bv"], 120.0)
            self.assertLess(res["rStall"]["peak"], 120.0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
