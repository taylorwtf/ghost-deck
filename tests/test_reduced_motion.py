#!/usr/bin/env python3
"""Regression tests for the unified reduced-motion system, #motionBtn toggle, and sleep suppression."""

import functools
import os
import re
import shutil
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

INDEX_HTML = os.path.join(DECK_DIR, "index.html")


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


class TestReducedMotionStatic(unittest.TestCase):
    def test_markup_css_and_es5_syntax(self):
        html = _read_index_html()

        # #bootVid must not have unconditional autoplay attribute
        vid_match = re.search(r'<video[^>]*id="bootVid"[^>]*>', html)
        self.assertIsNotNone(vid_match, "Expected #bootVid markup")
        self.assertNotIn("autoplay", vid_match.group(0), "#bootVid must not set autoplay unconditionally")

        # #motionBtn semantic button inside #tbtns
        tbtns_match = re.search(r'<div id="tbtns">(.*?)</div>', html, re.DOTALL)
        self.assertIsNotNone(tbtns_match, "Expected #tbtns markup")
        self.assertRegex(
            tbtns_match.group(1),
            r'<button\s+type="button"\s+class="tb"\s+id="motionBtn"\s+aria-pressed="false">FX</button>',
        )

        # CSS rules for both OS media query and body.reduced-motion class
        style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(style_match)
        css = style_match.group(1)
        self.assertIn("body.reduced-motion", css)
        self.assertIn("@media (prefers-reduced-motion:reduce)", css)
        self.assertIn("body.reduced-motion #bootHero .logo-beam{display:none!important}", css)
        self.assertIn(
            "body.sleep #light.alert,body.sleep #bootOpImg,body.sleep #bootz .bootbar i.scan{animation:none}",
            css,
        )

        # Centralized helpers & ES5 syntax check
        self.assertIn("function syncBodyClasses()", html)
        self.assertIn('MOTION_PREF_KEY="deck_reduced_motion"', html)
        self.assertIn("addListener", html)

        acorn = shutil.which("acorn")
        if not acorn and os.path.exists("/opt/npm-tools/node_modules/.bin/acorn"):
            acorn = "/opt/npm-tools/node_modules/.bin/acorn"
        if acorn:
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL)
            for idx, script in enumerate(scripts):
                if not script.strip():
                    continue
                proc = subprocess.run(
                    [acorn, "--ecma5", "--silent"],
                    input=script,
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Inline script #{idx} failed acorn --ecma5 check:\n{proc.stderr}",
                )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestReducedMotionBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_page(self, width=1280, height=800, reduced_motion="no-preference"):
        ctx = self.browser.new_context(
            viewport={"width": width, "height": height},
            reduced_motion=reduced_motion,
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        # Provide field stub so FIELD view renders FIMG cleanly.
        now_s = int(time.time())
        page.route(
            "**/api/field*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=(
                    '{"t0":%d,"t1":%d,"mins":60,"wifi":[{"k":"aa:bb:cc:dd:ee:01","ssid":"TEST_AP",'
                    '"mhz":2437,"pts":[[%d,-55],[%d,-54]]}],"lte":[],"evts":[]}'
                    % (now_s - 3600, now_s, now_s - 600, now_s - 60)
                ),
            ),
        )
        page.route(
            "**/api/operators*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=(
                    '{"active":{"id":"recon01","name":"RECON01","source":"local",'
                    '"video":"/assets/operator_splash.mp4?v=mindelta1",'
                    '"portrait":"/assets/operator_rig.webp?v=rig2"},"items":[],"grok_ready":false}'
                ),
            ),
        )
        page.add_init_script(
            """(function() {
                window.__rafCount = 0;
                var origRaf = window.requestAnimationFrame.bind(window);
                window.requestAnimationFrame = function(cb) {
                    window.__rafCount++;
                    return origRaf(cb);
                };
            })();"""
        )
        page.goto(self.base_url, wait_until="load")
        page.wait_for_timeout(350)
        return ctx, page, errors

    def _measure_raf_over_ms(self, page, duration_ms=1500, pause_live=False):
        page.evaluate(
            """(pauseLive) => {
                if (pauseLive && typeof pauseLiveLink === 'function') pauseLiveLink();
                window.__rafCount = 0;
            }""",
            pause_live,
        )
        page.wait_for_timeout(duration_ms)
        return page.evaluate("() => window.__rafCount")

    def test_os_prefers_reduced_motion_suppresses_css_video_boot_morph_and_raf(self):
        ctx, page, errors = self._open_page(1280, 800, reduced_motion="reduce")
        try:
            # Force #light.alert and .bootbar i.scan to verify all 9 @keyframes targets
            boot_check = page.evaluate(
                """() => {
                    var light = document.getElementById('light');
                    if (light) light.classList.add('alert');
                    var bi = document.getElementById('booti');
                    if (bi) bi.className = 'scan';

                    var animSelectors = [
                        '#light.alert',
                        '#bootOpImg',
                        '.bc-corner',
                        '.op-badge',
                        '#bootHero .logo-well',
                        '#bootHero .logo-beam',
                        '#bootHero .logo',
                        '#bootHero .brand-title',
                        '#bootHero .bglyph',
                        '#bootHero .brand-sub',
                        '#bootz #enterB',
                        '#bootHero .enter-hint',
                        '#bootBezel',
                        '#bootz .bootbar i.scan'
                    ];
                    var anims = {};
                    for (var i = 0; i < animSelectors.length; i++) {
                        var el = document.querySelector(animSelectors[i]);
                        anims[animSelectors[i]] = el ? getComputedStyle(el).animationName : 'MISSING';
                    }

                    var visSelectors = [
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
                    for (var j = 0; j < visSelectors.length; j++) {
                        var ve = document.querySelector(visSelectors[j]);
                        opacities[visSelectors[j]] = ve ? getComputedStyle(ve).opacity : 'MISSING';
                    }

                    var beam = document.querySelector('#bootHero .logo-beam');
                    var vid = document.getElementById('bootVid');
                    var img = document.getElementById('bootOpImg');
                    var btn = document.getElementById('motionBtn');
                    return {
                        bodyHasReduced: document.body.classList.contains('reduced-motion'),
                        anims: anims,
                        opacities: opacities,
                        beamDisplay: beam ? getComputedStyle(beam).display : 'MISSING',
                        vidPaused: vid ? vid.paused : null,
                        vidDisplay: vid ? getComputedStyle(vid).display : null,
                        imgDisplay: img ? getComputedStyle(img).display : null,
                        btnPressed: btn ? btn.getAttribute('aria-pressed') : null,
                        btnText: btn ? btn.textContent : null
                    };
                }"""
            )
            self.assertTrue(boot_check["bodyHasReduced"])
            self.assertEqual(boot_check["btnPressed"], "true")
            self.assertEqual(boot_check["btnText"], "FX OFF")
            for sel, anim_name in boot_check["anims"].items():
                self.assertEqual(anim_name, "none", f"Expected animationName==='none' on {sel}, got {anim_name}")
            for sel, op in boot_check["opacities"].items():
                self.assertEqual(op, "1", f"Expected opacity==='1' on {sel}, got {op}")
            self.assertEqual(boot_check["beamDisplay"], "none")
            self.assertTrue(boot_check["vidPaused"], "#bootVid must be paused under reduced motion")
            self.assertEqual(boot_check["vidDisplay"], "none")
            self.assertNotEqual(boot_check["imgDisplay"], "none")

            # Idle rAF count on boot splash over 1.5s must be 0
            boot_raf = self._measure_raf_over_ms(page, 1500)
            self.assertEqual(boot_raf, 0, f"Expected 0 idle rAF on boot under reduced motion, got {boot_raf}")

            # Clicking #enterB must dismiss #bootz immediately (no 440ms morph)
            t0 = time.monotonic()
            page.locator("#enterB").click()
            removed = page.evaluate("() => !document.getElementById('bootz')")
            dt_ms = (time.monotonic() - t0) * 1000.0
            self.assertTrue(removed, "#bootz should be removed immediately under reduced motion")
            self.assertLess(dt_ms, 300.0, f"Expected immediate #bootz dismissal, took {dt_ms:.1f}ms")

            # Feed live telemetry so HUD scope & OpRig would normally animate at 60fps
            page.evaluate(
                """() => {
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    if (typeof updateHudScope === 'function') {
                        updateHudScope([{skey: 'w:1', id: 'ALPHA', sig: -48, mhz: 2437, type: 'wifi'}]);
                    }
                }"""
            )
            page.wait_for_timeout(120)
            hud_raf = self._measure_raf_over_ms(page, 1500, pause_live=True)
            self.assertEqual(hud_raf, 0, f"Expected 0 idle rAF on HUD under reduced motion, got {hud_raf}")

            # New telemetry update still updates HUD scope meta and peak state
            meta_txt = page.evaluate(
                """() => {
                    if (typeof updateHudScope === 'function') {
                        updateHudScope([
                            {skey: 'w:1', id: 'ALPHA', sig: -48, mhz: 2437, type: 'wifi'},
                            {skey: 'w:2', id: 'BRAVO', sig: -39, mhz: 5180, type: 'wifi'}
                        ]);
                    }
                    return document.getElementById('scopeMeta').textContent;
                }"""
            )
            self.assertIn("2 ACTIVE CARRIERS", meta_txt)
            self.assertIn("-39 dBm", meta_txt)

            # Switch to FIELD view and verify 0 idle rAF over 1.5s
            page.evaluate("() => setView('field')")
            page.wait_for_timeout(250)
            field_raf = self._measure_raf_over_ms(page, 1500, pause_live=True)
            self.assertEqual(field_raf, 0, f"Expected 0 idle rAF on FIELD under reduced motion, got {field_raf}")

            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_motion_toggle_persists_controls_loops_and_preserves_body_classes(self):
        ctx, page, errors = self._open_page(1280, 800, reduced_motion="no-preference")
        try:
            # Dismiss boot splash
            page.locator("#enterB").click()
            page.wait_for_timeout(520)

            # Inject live telemetry so HUD loops are actively running
            page.evaluate(
                """() => {
                    if (typeof pauseLiveLink === 'function') pauseLiveLink();
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    if (typeof tickClock === 'function') tickClock();
                    if (typeof updateHudScope === 'function') {
                        updateHudScope([{skey: 'w:1', id: 'ALPHA', sig: -50, mhz: 2412, type: 'wifi'}]);
                    }
                }"""
            )
            page.wait_for_timeout(100)
            active_raf = self._measure_raf_over_ms(page, 300)
            self.assertGreater(active_raf, 5, f"Expected active rAF before toggle, got {active_raf}")

            # Verify keyboard focus outline on #motionBtn
            page.locator("#motionBtn").focus()
            focus_info = page.evaluate(
                """() => {
                    var el = document.getElementById('motionBtn');
                    var cs = getComputedStyle(el);
                    return {
                        focused: document.activeElement === el,
                        outlineStyle: cs.outlineStyle,
                        outlineWidth: parseFloat(cs.outlineWidth) || 0
                    };
                }"""
            )
            self.assertTrue(focus_info["focused"])
            self.assertNotEqual(focus_info["outlineStyle"], "none")
            self.assertGreaterEqual(focus_info["outlineWidth"], 2.0)

            # Click #motionBtn to enable reduced motion
            page.locator("#motionBtn").click()
            page.wait_for_timeout(120)
            on_state = page.evaluate(
                """() => ({
                    hasReduced: document.body.classList.contains('reduced-motion'),
                    pressed: document.getElementById('motionBtn').getAttribute('aria-pressed'),
                    text: document.getElementById('motionBtn').textContent,
                    stored: localStorage.getItem('deck_reduced_motion')
                })"""
            )
            self.assertTrue(on_state["hasReduced"])
            self.assertEqual(on_state["pressed"], "true")
            self.assertEqual(on_state["text"], "FX OFF")
            self.assertEqual(on_state["stored"], "true")

            paused_raf = self._measure_raf_over_ms(page, 1500, pause_live=True)
            self.assertEqual(paused_raf, 0, f"Expected 0 idle rAF after enabling #motionBtn, got {paused_raf}")

            # Toggling NIGHT and switching patrol/hunt/sleep must preserve body.reduced-motion
            page.locator("#nightBtn").click()
            for scene in ("hunt", "sleep", "patrol"):
                page.evaluate("(sc) => applyScene(sc)", scene)
                cls_state = page.evaluate(
                    """() => ({
                        night: document.body.classList.contains('night'),
                        sleep: document.body.classList.contains('sleep'),
                        reduced: document.body.classList.contains('reduced-motion')
                    })"""
                )
                self.assertTrue(cls_state["night"], f"night lost on scene={scene}")
                self.assertEqual(cls_state["sleep"], scene == "sleep", f"sleep mismatch on scene={scene}")
                self.assertTrue(cls_state["reduced"], f"reduced-motion lost on scene={scene}")

            # Reload and confirm persistence from localStorage
            page.reload(wait_until="load")
            page.wait_for_timeout(250)
            reloaded = page.evaluate(
                """() => ({
                    hasReduced: document.body.classList.contains('reduced-motion'),
                    pressed: document.getElementById('motionBtn').getAttribute('aria-pressed'),
                    stored: localStorage.getItem('deck_reduced_motion')
                })"""
            )
            self.assertTrue(reloaded["hasReduced"])
            self.assertEqual(reloaded["pressed"], "true")
            self.assertEqual(reloaded["stored"], "true")

            # Dismiss splash and toggle #motionBtn back OFF -> loops resume
            page.locator("#enterB").click()
            page.wait_for_timeout(120)
            page.evaluate(
                """() => {
                    if (typeof pauseLiveLink === 'function') pauseLiveLink();
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    if (typeof tickClock === 'function') tickClock();
                    if (typeof updateHudScope === 'function') {
                        updateHudScope([{skey: 'w:1', id: 'ALPHA', sig: -50, mhz: 2412, type: 'wifi'}]);
                    }
                }"""
            )
            page.locator("#motionBtn").click()
            page.wait_for_timeout(100)
            off_state = page.evaluate(
                """() => ({
                    hasReduced: document.body.classList.contains('reduced-motion'),
                    pressed: document.getElementById('motionBtn').getAttribute('aria-pressed'),
                    text: document.getElementById('motionBtn').textContent,
                    stored: localStorage.getItem('deck_reduced_motion')
                })"""
            )
            self.assertFalse(off_state["hasReduced"])
            self.assertEqual(off_state["pressed"], "false")
            self.assertEqual(off_state["text"], "FX")
            self.assertEqual(off_state["stored"], "false")

            resumed_raf = self._measure_raf_over_ms(page, 300)
            self.assertGreater(resumed_raf, 5, f"Expected loops to resume after toggling FX back on, got {resumed_raf}")

            # Sleep mode suppression when reduced motion is OFF
            page.evaluate(
                """() => {
                    var light = document.getElementById('light');
                    if (light) light.classList.add('alert');
                    applyScene('sleep');
                }"""
            )
            page.wait_for_timeout(150)
            sleep_anim = page.evaluate("() => getComputedStyle(document.getElementById('light')).animationName")
            self.assertEqual(sleep_anim, "none", "#light.alert must stop animating in sleep mode")
            sleep_raf = self._measure_raf_over_ms(page, 1500, pause_live=True)
            self.assertEqual(sleep_raf, 0, f"Expected 0 idle rAF in sleep mode, got {sleep_raf}")

            # Leaving sleep mode restores loops when reduced motion is OFF
            page.evaluate("() => applyScene('patrol')")
            page.wait_for_timeout(100)
            patrol_raf = self._measure_raf_over_ms(page, 300)
            self.assertGreater(patrol_raf, 5, f"Expected loops to resume after leaving sleep, got {patrol_raf}")

            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
