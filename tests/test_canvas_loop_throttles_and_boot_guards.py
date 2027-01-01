"""Regression tests for local canvas loop throttles, BOOT_OPAQUE guards, and delta-time physics."""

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

from tests.test_boot_teardown_cleanup import _extract_boot_iife
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)
from tests.test_terrain_and_boot_perf import _extract_function_body

ACORN_BIN = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
if not os.path.exists(ACORN_BIN):
    ACORN_BIN = None


class TestCanvasLoopThrottlesStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.draw_op_body = _extract_function_body(cls.html, "function drawOpRig(now)")
        cls.tick_body = _extract_function_body(cls.html, "function tick()")
        cls.done_body = _extract_function_body(cls.html, "function done()")
        cls.stop_anim_body = _extract_function_body(cls.html, "function stopAnim()")
        cls.set_view_body = _extract_function_body(cls.html, "function setView(v)")
        cls.boot_iife = _extract_boot_iife(cls.html)

    def test_boot_opaque_and_start_stop_helpers_present(self):
        self.assertIn("var BOOT_OPAQUE=", self.html)
        self.assertIn("function isBootOpaque()", self.html)
        self.assertIn("function startHudScopeLoop()", self.html)
        self.assertIn("function stopHudScopeLoop()", self.html)
        self.assertIn("function startOpRig()", self.html)
        self.assertIn("function stopOpRig()", self.html)
        self.assertIn("BOOT_OPAQUE=false", self.done_body)
        self.assertIn("startHudScopeLoop", self.done_body)
        self.assertIn("startOpRig", self.done_body)
        self.assertIn("stopHudScopeLoop", self.set_view_body)
        self.assertIn("stopOpRig", self.set_view_body)
        self.assertIn("startHudScopeLoop", self.set_view_body)
        self.assertIn("startOpRig", self.set_view_body)
        self.assertIn("bootTickTimer", self.stop_anim_body)
        self.assertIn('document.removeEventListener("visibilitychange",onBootVisibility)', self.stop_anim_body)

    def test_dt_clamped_to_100ms_and_fixed_step_boot_springs(self):
        self.assertIn("Math.min(0.1,rawDt)", self.hud_body)
        self.assertIn("Math.min(0.1,Math.max(0,", self.draw_op_body)
        self.assertIn("Math.min(0.1,Math.max(0,", self.tick_body)
        self.assertIn("var maxStep=0.0167", self.tick_body)
        self.assertIn("6.0*subDt", self.tick_body)
        self.assertNotIn("binPeak[sb]-0.10", self.tick_body)
        self.assertNotIn("frame%4===0", self.tick_body)
        self.assertIn("document.hidden", self.tick_body)

    @unittest.skipIf(ACORN_BIN is None, "acorn is not installed")
    def test_all_inline_scripts_parse_strict_es5(self):
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertTrue(scripts, "Expected at least one inline script in deck/index.html")
        for idx, script in enumerate(scripts):
            if not script.strip():
                continue
            proc = subprocess.run(
                [ACORN_BIN, "--ecma5", "--silent"],
                input=script,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on inline script #{idx}: {proc.stderr}",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestCanvasLoopThrottlesBrowser(unittest.TestCase):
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

    def _new_monitored_page(self):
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
                window.__loopStats = {
                    bootDraws: [],
                    hudDraws: [],
                    opDraws: [],
                    hudRafs: 0,
                    opRafs: 0,
                    bootRafs: 0
                };
                var origClearRect = CanvasRenderingContext2D.prototype.clearRect;
                CanvasRenderingContext2D.prototype.clearRect = function() {
                    var id = this.canvas && this.canvas.id;
                    var now = performance.now();
                    if (id === "bootCanvas") window.__loopStats.bootDraws.push(now);
                    if (id === "opCanvas") window.__loopStats.opDraws.push(now);
                    return origClearRect.apply(this, arguments);
                };
                var origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
                CanvasRenderingContext2D.prototype.drawImage = function(img) {
                    var id = this.canvas && this.canvas.id;
                    if (id === "hudScopeC" && img === window.HUD_WF) {
                        window.__loopStats.hudDraws.push(performance.now());
                    }
                    return origDrawImage.apply(this, arguments);
                };
                var origRAF = window.requestAnimationFrame.bind(window);
                window.requestAnimationFrame = function(cb) {
                    if (cb && cb.name === "hudScopeLoop") window.__loopStats.hudRafs++;
                    if (cb && cb.name === "drawOpRig") window.__loopStats.opRafs++;
                    if (cb && cb.name === "tick") window.__loopStats.bootRafs++;
                    return origRAF(cb);
                };
            })();
            """
        )
        _install_api_stubs(page)
        page.goto(self.base_url, wait_until="load")
        return ctx, page, errors

    def test_hud_loops_deferred_during_opaque_boot_and_throttled_after_enter(self):
        ctx, page, errors = self._new_monitored_page()
        try:
            # Observe during cold boot while #bootz is opaque
            page.wait_for_timeout(600)
            during_boot = page.evaluate(
                """() => ({
                    bootOpaque: window.BOOT_OPAQUE,
                    hudDraws: window.__loopStats.hudDraws.length,
                    opDraws: window.__loopStats.opDraws.length,
                    hudRafs: window.__loopStats.hudRafs,
                    opRafs: window.__loopStats.opRafs,
                    bootDraws: window.__loopStats.bootDraws.slice()
                })"""
            )
            self.assertTrue(during_boot["bootOpaque"], "BOOT_OPAQUE should start true on cold boot")
            self.assertEqual(during_boot["hudDraws"], 0, f"hudScopeLoop drew under opaque #bootz: {during_boot}")
            self.assertEqual(during_boot["opDraws"], 0, f"drawOpRig drew under opaque #bootz: {during_boot}")
            self.assertEqual(during_boot["hudRafs"], 0, f"hudScopeLoop scheduled rAF under #bootz: {during_boot}")
            self.assertEqual(during_boot["opRafs"], 0, f"drawOpRig scheduled rAF under #bootz: {during_boot}")
            self.assertGreaterEqual(len(during_boot["bootDraws"]), 5, "bootCanvas should draw during cold boot")

            # Verify bootCanvas draw intervals respect >= 33ms throttle (allow 2ms clock jitter)
            boot_dts = [
                during_boot["bootDraws"][i] - during_boot["bootDraws"][i - 1]
                for i in range(1, len(during_boot["bootDraws"]))
            ]
            self.assertTrue(
                all(dt >= 31.0 for dt in boot_dts),
                f"bootCanvas drew faster than 33ms cap: {boot_dts}",
            )

            # Click ENTER DECK -> BOOT_OPAQUE flips false, both HUD loops start cleanly
            page.locator("#enterB").click()
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_CONS = [
                        { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ];
                }"""
            )
            page.wait_for_timeout(700)
            after_enter = page.evaluate(
                """() => ({
                    bootOpaque: window.BOOT_OPAQUE,
                    hudDraws: window.__loopStats.hudDraws.slice(),
                    opDraws: window.__loopStats.opDraws.slice()
                })"""
            )
            self.assertFalse(after_enter["bootOpaque"], "BOOT_OPAQUE should flip false when done() runs")
            self.assertGreaterEqual(len(after_enter["hudDraws"]), 5, f"hudScopeLoop did not start: {after_enter}")
            self.assertGreaterEqual(len(after_enter["opDraws"]), 4, f"drawOpRig did not start: {after_enter}")

            # Verify hudScopeLoop respects >= 50ms interval and drawOpRig respects >= 66ms interval
            hud_dts = [
                after_enter["hudDraws"][i] - after_enter["hudDraws"][i - 1]
                for i in range(1, len(after_enter["hudDraws"]))
            ]
            op_dts = [
                after_enter["opDraws"][i] - after_enter["opDraws"][i - 1]
                for i in range(1, len(after_enter["opDraws"]))
            ]
            self.assertTrue(
                all(dt >= 48.0 for dt in hud_dts),
                f"hudScopeLoop drew faster than 50ms cap: {hud_dts}",
            )
            self.assertTrue(
                all(dt >= 60.0 for dt in op_dts),
                f"drawOpRig drew faster than 66ms cap: {op_dts}",
            )

            # Switch away from HUD -> both HUD loops stop scheduling/drawing
            page.evaluate(
                """() => {
                    window.setView("wifi");
                    window.__loopStats.hudDraws = [];
                    window.__loopStats.opDraws = [];
                    window.__loopStats.hudRafs = 0;
                    window.__loopStats.opRafs = 0;
                }"""
            )
            page.wait_for_timeout(300)
            away = page.evaluate(
                """() => ({
                    hudDraws: window.__loopStats.hudDraws.length,
                    opDraws: window.__loopStats.opDraws.length,
                    hudRafs: window.__loopStats.hudRafs,
                    opRafs: window.__loopStats.opRafs
                })"""
            )
            self.assertEqual(away["hudDraws"], 0, f"hudScopeLoop kept drawing off-HUD: {away}")
            self.assertEqual(away["opDraws"], 0, f"drawOpRig kept drawing off-HUD: {away}")
            self.assertEqual(away["hudRafs"], 0, f"hudScopeLoop kept scheduling rAF off-HUD: {away}")
            self.assertEqual(away["opRafs"], 0, f"drawOpRig kept scheduling rAF off-HUD: {away}")

            # Return to HUD -> both loops resume cleanly
            page.evaluate("() => { window.lastMsg = Date.now(); window.setView('hud'); }")
            page.wait_for_timeout(300)
            back = page.evaluate(
                """() => ({
                    hudDraws: window.__loopStats.hudDraws.length,
                    opDraws: window.__loopStats.opDraws.length
                })"""
            )
            self.assertGreaterEqual(back["hudDraws"], 2, f"hudScopeLoop did not resume: {back}")
            self.assertGreaterEqual(back["opDraws"], 2, f"drawOpRig did not resume: {back}")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()

    def test_visibilitychange_hidden_stops_boot_and_hud_loops_and_resumes_cleanly(self):
        ctx, page, errors = self._new_monitored_page()
        try:
            page.wait_for_timeout(400)
            # Hide during cold boot -> bootCanvas stops drawing
            page.evaluate(
                """() => {
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return true; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__loopStats.bootDraws = [];
                    window.__loopStats.bootRafs = 0;
                }"""
            )
            page.wait_for_timeout(250)
            boot_hidden = page.evaluate(
                "() => ({ draws: window.__loopStats.bootDraws.length, rafs: window.__loopStats.bootRafs })"
            )
            self.assertEqual(boot_hidden["draws"], 0, f"bootCanvas kept drawing while hidden: {boot_hidden}")
            self.assertEqual(boot_hidden["rafs"], 0, f"bootCanvas kept scheduling rAF while hidden: {boot_hidden}")

            # Restore visibility -> bootCanvas resumes
            page.evaluate(
                """() => {
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return false; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            page.wait_for_timeout(250)
            boot_resumed = page.evaluate("() => window.__loopStats.bootDraws.length")
            self.assertGreaterEqual(boot_resumed, 3, "bootCanvas did not resume after visibility restore")

            # Enter HUD, then hide -> both HUD loops stop scheduling and drawing
            page.locator("#enterB").click()
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    window.HUD_CONS = [
                        { skey: "w:1", id: "AP1", type: "WIFI BSS", mhz: 2437, sig: -48 }
                    ];
                }"""
            )
            page.wait_for_timeout(550)
            page.evaluate(
                """() => {
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return true; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                    window.__loopStats.hudDraws = [];
                    window.__loopStats.opDraws = [];
                    window.__loopStats.hudRafs = 0;
                    window.__loopStats.opRafs = 0;
                }"""
            )
            page.wait_for_timeout(250)
            hud_hidden = page.evaluate(
                """() => ({
                    hudDraws: window.__loopStats.hudDraws.length,
                    opDraws: window.__loopStats.opDraws.length,
                    hudRafs: window.__loopStats.hudRafs,
                    opRafs: window.__loopStats.opRafs
                })"""
            )
            self.assertEqual(hud_hidden["hudDraws"], 0, f"hudScopeLoop drew while hidden: {hud_hidden}")
            self.assertEqual(hud_hidden["opDraws"], 0, f"drawOpRig drew while hidden: {hud_hidden}")
            self.assertEqual(hud_hidden["hudRafs"], 0, f"hudScopeLoop scheduled rAF while hidden: {hud_hidden}")
            self.assertEqual(hud_hidden["opRafs"], 0, f"drawOpRig scheduled rAF while hidden: {hud_hidden}")

            # Restore visibility -> both HUD loops resume
            page.evaluate(
                """() => {
                    window.lastMsg = Date.now();
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return false; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            page.wait_for_timeout(300)
            hud_resumed = page.evaluate(
                "() => ({ hudDraws: window.__loopStats.hudDraws.length, opDraws: window.__loopStats.opDraws.length })"
            )
            self.assertGreaterEqual(hud_resumed["hudDraws"], 2, f"hudScopeLoop did not resume: {hud_resumed}")
            self.assertGreaterEqual(hud_resumed["opDraws"], 2, f"drawOpRig did not resume: {hud_resumed}")
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
