"""Regression tests for OS prefers-reduced-motion support and sleep mode suppression."""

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


class TestReducedMotionStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()

    def test_prefers_reduced_motion_css_block_and_chrome56_safe(self):
        style_match = re.search(r"<style>(.*?)</style>", self.html, re.DOTALL)
        self.assertIsNotNone(style_match)
        css = style_match.group(1)

        rm_match = re.search(
            r"@media\s*\(prefers-reduced-motion\s*:\s*reduce\)\s*\{(.*?)\n\}",
            css,
            re.DOTALL,
        )
        self.assertIsNotNone(rm_match, "Expected @media (prefers-reduced-motion: reduce) block")
        rm_css = rm_match.group(1)
        self.assertIn("animation:none!important", rm_css)
        self.assertIn("transition:none!important", rm_css)
        self.assertIn("opacity:1;transform:none", rm_css)
        self.assertIn("#bootHero .logo-beam{display:none}", rm_css)

        # Verify body.sleep targets #light.alert instead of static .pulse
        self.assertNotIn("body.sleep .pulse{animation:none}", css)
        self.assertIn("body.sleep #light.alert", css)

    def test_boot_vid_has_no_unconditional_autoplay_attribute(self):
        m = re.search(r"<video\b[^>]*id=\"bootVid\"[^>]*>", self.html)
        self.assertIsNotNone(m, "Expected <video id=\"bootVid\"> tag")
        self.assertNotRegex(m.group(0), r"\bautoplay\b")

    def test_motion_helpers_present_and_strict_es5(self):
        self.assertIn("function isReducedMotion()", self.html)
        self.assertIn("function isMotionPaused()", self.html)
        self.assertIn("prefers-reduced-motion: reduce", self.html)
        self.assertIn('addEventListener("change",onReducedMotionChange)', self.html)
        self.assertIn("addListener(onReducedMotionChange)", self.html)

        # Ensure no motion toggle button was added to #tbtns
        tbtns_m = re.search(r'<div id="tbtns">(.*?)</div>', self.html)
        self.assertIsNotNone(tbtns_m)
        self.assertNotIn("motion", tbtns_m.group(1).lower())
        self.assertNotIn("reduced", tbtns_m.group(1).lower())

        # Strict ES5 parse check with acorn if installed
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.DOTALL)
            self.assertGreaterEqual(len(scripts), 1)
            for idx, body in enumerate(scripts):
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=body,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Inline script #{idx} failed acorn --ecma5:\n{proc.stderr}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestReducedMotionAndSleepBrowser(unittest.TestCase):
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

    def _open_page(self, reduced_motion="no-preference", boot_param=None):
        ctx = self.browser.new_context(
            viewport={"width": 1280, "height": 800},
            reduced_motion=reduced_motion,
        )
        ctx.add_init_script(
            """
            (function() {
                window.__rafCount = 0;
                var origRAF = window.requestAnimationFrame.bind(window);
                window.requestAnimationFrame = function(cb) {
                    window.__rafCount++;
                    return origRAF(cb);
                };
                window.__wsInstances = [];
                window.WebSocket = function(url) {
                    this.url = url;
                    this.readyState = 1;
                    this.close = function() { this.readyState = 3; };
                    window.__wsInstances.push(this);
                };
            })();
            """
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        url = (
            f"{self.base_url}?boot={boot_param}"
            if boot_param is not None
            else self.base_url
        )
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_selector("#main", timeout=10000)
        page.wait_for_timeout(350)
        return ctx, page, errors

    def test_reduced_motion_suppresses_css_video_and_boot_raf(self):
        ctx, page, errors = self._open_page(reduced_motion="reduce", boot_param=None)
        try:
            # Verify all 9 keyframe animations report animationName === "none",
            # boot elements are visible (opacity 1), logo-beam is hidden, and #bootVid is paused.
            state = page.evaluate(
                """() => {
                    var light = document.getElementById('light');
                    light.classList.add('alert');
                    var bar = document.querySelector('#bootz .bootbar i');
                    if (bar) bar.classList.add('scan');

                    var selectors = [
                        '#light.alert',
                        '.bc-corner',
                        '#bootHero .logo-well',
                        '#bootHero .logo-beam',
                        '#bootHero .logo',
                        '.op-badge',
                        '#bootHero .brand-title',
                        '#bootOpImg',
                        '#bootHero .bglyph',
                        '#bootHero .brand-sub',
                        '#bootz #enterB',
                        '#bootHero .enter-hint',
                        '#bootBezel',
                        '#bootz .bootbar i.scan'
                    ];
                    var anims = {};
                    for (var i = 0; i < selectors.length; i++) {
                        var el = document.querySelector(selectors[i]);
                        anims[selectors[i]] = el ? getComputedStyle(el).animationName : 'MISSING';
                    }

                    var visibleSelectors = [
                        '.bc-corner',
                        '#bootHero .logo-well',
                        '#bootHero .logo',
                        '.op-badge',
                        '#bootHero .brand-title',
                        '#bootHero .bglyph',
                        '#bootHero .brand-sub',
                        '#bootz #enterB',
                        '#bootHero .enter-hint',
                        '#bootBezel'
                    ];
                    var opacities = {};
                    for (var j = 0; j < visibleSelectors.length; j++) {
                        var vel = document.querySelector(visibleSelectors[j]);
                        opacities[visibleSelectors[j]] = vel ? getComputedStyle(vel).opacity : 'MISSING';
                    }

                    var beam = document.querySelector('#bootHero .logo-beam');
                    var bv = document.getElementById('bootVid');
                    var cv = document.getElementById('bootCanvas');
                    var nonBlackPx = 0;
                    if (cv && cv.width > 0 && cv.height > 0) {
                        var data = cv.getContext('2d').getImageData(0, 0, cv.width, cv.height).data;
                        for (var p = 0; p < data.length; p += 16) {
                            if (data[p] > 10 || data[p + 1] > 10 || data[p + 2] > 10) {
                                nonBlackPx++;
                                if (nonBlackPx >= 20) break;
                            }
                        }
                    }

                    return {
                        isMotionPaused: isMotionPaused(),
                        anims: anims,
                        opacities: opacities,
                        beamDisplay: beam ? getComputedStyle(beam).display : 'MISSING',
                        vidPaused: bv ? bv.paused : null,
                        vidAutoplayAttr: bv ? bv.hasAttribute('autoplay') : null,
                        bootRaf: BOOT_RAF,
                        hudRaf: HUD_RAF,
                        nonBlackPx: nonBlackPx
                    };
                }"""
            )

            self.assertTrue(state["isMotionPaused"])
            for sel, anim_name in state["anims"].items():
                self.assertEqual(
                    anim_name, "none", f"Expected animationName === 'none' on {sel}, got {anim_name}"
                )
            for sel, op_val in state["opacities"].items():
                self.assertEqual(
                    op_val, "1", f"Expected opacity === '1' on {sel}, got {op_val}"
                )
            self.assertEqual(state["beamDisplay"], "none")
            self.assertTrue(state["vidPaused"])
            self.assertFalse(state["vidAutoplayAttr"])
            self.assertEqual(state["bootRaf"], 0)
            self.assertEqual(state["hudRaf"], 0)
            self.assertGreaterEqual(state["nonBlackPx"], 20, "Expected static boot canvas snapshot to render")

            # Measure idle requestAnimationFrame count over 1.5s on boot splash: must be 0.
            page.evaluate("() => { window.__rafCount = 0; }")
            page.wait_for_timeout(1550)
            idle_boot_rafs = page.evaluate("() => window.__rafCount")
            self.assertEqual(idle_boot_rafs, 0, f"Expected 0 idle rAF calls on boot, got {idle_boot_rafs}")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_reduced_motion_hud_and_field_halt_and_runtime_toggle_resumes(self):
        ctx, page, errors = self._open_page(reduced_motion="reduce", boot_param="0")
        try:
            # Push live telemetry on HUD and let single static frame settle.
            page.evaluate(
                """() => {
                    IS_CACHED = false;
                    lastMsg = Date.now();
                    updateHudScope([
                        { id: 'RM-AP-01', skey: 'wifi:aa:bb:cc:dd:ee:11', type: 'WIFI BSS', mhz: 2437, sig: -46 }
                    ]);
                    tickClock();
                }"""
            )
            page.wait_for_timeout(150)

            hud_state = page.evaluate(
                """() => ({
                    hudRaf: HUD_RAF,
                    opState: document.getElementById('opState').textContent,
                    scene: SCENE
                })"""
            )
            self.assertEqual(hud_state["hudRaf"], 0)
            self.assertEqual(hud_state["scene"], "patrol")
            self.assertEqual(hud_state["opState"], "TRACKING 1")

            # Measure 1.5s idle window on HUD: 0 rAF calls.
            page.evaluate("() => { window.__rafCount = 0; }")
            page.wait_for_timeout(1550)
            idle_hud_rafs = page.evaluate("() => window.__rafCount")
            self.assertEqual(idle_hud_rafs, 0, f"Expected 0 idle rAF calls on HUD, got {idle_hud_rafs}")

            # Switch to FIELD view, wait for field image, let single static frame settle.
            page.evaluate("() => setView('field')")
            page.wait_for_function("() => !!FIMG", timeout=5000)
            page.wait_for_timeout(180)
            field_raf_before = page.evaluate("() => FRAF")
            self.assertEqual(field_raf_before, 0)

            # Measure 1.5s idle window on FIELD: 0 rAF calls.
            page.evaluate("() => { window.__rafCount = 0; }")
            page.wait_for_timeout(1550)
            idle_field_rafs = page.evaluate("() => window.__rafCount")
            self.assertEqual(idle_field_rafs, 0, f"Expected 0 idle rAF calls on FIELD, got {idle_field_rafs}")

            # Toggle OS reduced motion OFF at runtime: matchMedia listener resumes loops in patrol!
            page.evaluate("() => { setView('hud'); window.__rafCount = 0; }")
            page.wait_for_timeout(100)
            page.emulate_media(reduced_motion="no-preference")
            page.wait_for_timeout(350)
            resumed = page.evaluate(
                """() => ({
                    isMotionPaused: isMotionPaused(),
                    hudRaf: HUD_RAF,
                    rafCount: window.__rafCount
                })"""
            )
            self.assertFalse(resumed["isMotionPaused"])
            self.assertGreater(resumed["hudRaf"], 0)
            self.assertGreaterEqual(resumed["rafCount"], 5)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_sleep_mode_suppresses_light_alert_and_loops_and_resumes_on_patrol(self):
        ctx, page, errors = self._open_page(reduced_motion="no-preference", boot_param="0")
        try:
            page.evaluate(
                """() => {
                    document.getElementById('light').classList.add('alert');
                    IS_CACHED = false;
                    lastMsg = Date.now();
                    updateHudScope([
                        { id: 'SLEEP-AP-01', skey: 'wifi:aa:bb:cc:dd:ee:22', type: 'WIFI BSS', mhz: 2437, sig: -50 }
                    ]);
                    tickClock();
                    applyScene('patrol');
                }"""
            )
            page.wait_for_timeout(150)

            patrol_light = page.evaluate("() => getComputedStyle(document.getElementById('light')).animationName")
            self.assertEqual(patrol_light, "pulse")

            # Enter sleep mode: #light.alert stops pulsing, canvas loops drop to 0 idle rAF.
            page.evaluate("() => applyScene('sleep')")
            page.wait_for_timeout(150)

            sleep_check = page.evaluate(
                """() => ({
                    lightAnim: getComputedStyle(document.getElementById('light')).animationName,
                    hudRaf: HUD_RAF,
                    isMotionPaused: isMotionPaused()
                })"""
            )
            self.assertEqual(sleep_check["lightAnim"], "none")
            self.assertEqual(sleep_check["hudRaf"], 0)
            self.assertTrue(sleep_check["isMotionPaused"])

            page.evaluate("() => { window.__rafCount = 0; }")
            page.wait_for_timeout(1550)
            sleep_idle_rafs = page.evaluate("() => window.__rafCount")
            self.assertEqual(sleep_idle_rafs, 0, f"Expected 0 idle rAF calls in sleep, got {sleep_idle_rafs}")

            # Return to patrol: #light.alert resumes pulsing and continuous rAF resumes.
            page.evaluate("() => { window.__rafCount = 0; applyScene('patrol'); }")
            page.wait_for_timeout(350)
            patrol_after = page.evaluate(
                """() => ({
                    lightAnim: getComputedStyle(document.getElementById('light')).animationName,
                    hudRaf: HUD_RAF,
                    rafCount: window.__rafCount,
                    isMotionPaused: isMotionPaused()
                })"""
            )
            self.assertEqual(patrol_after["lightAnim"], "pulse")
            self.assertGreater(patrol_after["hudRaf"], 0)
            self.assertGreaterEqual(patrol_after["rafCount"], 5)
            self.assertFalse(patrol_after["isMotionPaused"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
