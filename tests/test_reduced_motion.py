#!/usr/bin/env python3
"""Playwright and static regression tests for the unified reduced-motion system and toolbar toggle."""

import functools
import json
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


def _extract_block(src, start_marker, end_marker):
    start = src.index(start_marker)
    end = src.index(end_marker, start)
    return src[start:end]


class TestReducedMotionStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.css = cls.html.split("<style>", 1)[1].split("</style>", 1)[0]

    def test_css_rules_and_sleep_fix(self):
        self.assertIn("body.sleep #light.alert{animation:none}", self.css)
        self.assertNotIn("body.sleep .pulse{animation:none}", self.css)
        self.assertIn("@media (prefers-reduced-motion:reduce)", self.css)
        self.assertIn("body.reduced-motion #light.alert", self.css)
        self.assertIn("#bootHero .logo-beam{display:none!important}", self.css)

        # Chrome 56 CSS guardrails
        for pattern, label in (
            (r"\bdisplay\s*:\s*grid\b", "CSS Grid"),
            (r"(?<![a-zA-Z-])gap\s*:", "flexbox/grid gap"),
            (r"(?<![a-zA-Z-])inset\s*:", "CSS inset"),
            (r"\bclamp\s*\(", "CSS clamp()"),
            (r"(?<![a-zA-Z-])min\s*\(", "CSS min()"),
            (r"(?<![a-zA-Z-])max\s*\(", "CSS max()"),
            (r":focus-visible\b", "CSS :focus-visible"),
        ):
            self.assertIsNone(re.search(pattern, self.css), f"Forbidden CSS feature: {label}")

    def test_markup_motion_button_and_no_unconditional_bootvid_autoplay(self):
        self.assertIn(
            '<button type="button" class="tb" id="motionBtn" aria-pressed="false">MOTION</button>',
            self.html,
        )
        vid_match = re.search(r'<video[^>]*id="bootVid"[^>]*>', self.html)
        self.assertIsNotNone(vid_match)
        self.assertNotIn("autoplay", vid_match.group(0).lower())

    def test_motion_controller_is_chrome56_es5(self):
        ctrl = _extract_block(
            self.html,
            "/* Centralized ES5 Motion & Body Class Controller (Chrome 56 safe) */",
            "/* Shared ES5 A11Y helpers:",
        )
        self.assertIn("matchMedia", ctrl)
        self.assertIn("addEventListener", ctrl)
        self.assertIn("addListener", ctrl)
        self.assertIn("deck_reduced_motion", ctrl)
        self.assertIn("function syncBodyClasses()", ctrl)

        for pattern, label in (
            (r"\b(?:let|const)\s+", "let/const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ):
            self.assertIsNone(
                re.search(pattern, ctrl),
                f"Forbidden post-ES5 syntax in motion controller ({label})",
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
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _open_page(self, reduced_motion="no-preference", viewport=(1280, 800)):
        ctx = self.browser.new_context(
            viewport={"width": viewport[0], "height": viewport[1]},
            reduced_motion=reduced_motion,
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)
        page.route(
            "**/api/operator/list**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "active": {
                            "name": "RECON01",
                            "video": "/assets/operator_splash.mp4?v=mindelta1",
                            "portrait": "/assets/operator_rig.webp?v=rig2",
                            "source": "local",
                        },
                        "items": [],
                        "grok_ready": False,
                    }
                ),
            ),
        )
        page.add_init_script(
            """
            (function() {
                window.__rafCount = 0;
                var origRaf = window.requestAnimationFrame;
                window.requestAnimationFrame = function(cb) {
                    window.__rafCount++;
                    return origRaf.call(window, cb);
                };
            })();
            """
        )
        page.goto(self.base_url, wait_until="domcontentloaded")
        page.wait_for_selector("#bootz", state="attached", timeout=5000)
        page.wait_for_timeout(350)
        return ctx, page, errors

    def _measure_raf_over(self, page, ms=1500):
        page.evaluate("window.__rafCount = 0;")
        page.wait_for_timeout(ms)
        return page.evaluate("window.__rafCount")

    def test_os_prefers_reduced_motion_compliance_on_boot_and_hud(self):
        ctx, page, errors = self._open_page(reduced_motion="reduce")
        try:
            # Force #light.alert and .bootbar i.scan so all 9 keyframes targets are testable
            boot_check = page.evaluate(
                """() => {
                    var light = document.getElementById('light');
                    if (light) light.className = 'alert';
                    var bi = document.getElementById('booti');
                    if (bi) bi.className = 'scan';
                    var selectors = [
                        '#light.alert',
                        '#bootOpImg',
                        '.bc-corner',
                        '.op-badge',
                        '#bootHero .brand-sub',
                        '#bootz #enterB',
                        '#bootHero .enter-hint',
                        '#bootBezel',
                        '#bootHero .logo-well',
                        '#bootHero .logo-beam',
                        '#bootHero .logo',
                        '#bootHero .brand-title',
                        '#bootHero .bglyph',
                        '#bootz .bootbar i.scan'
                    ];
                    var anims = {};
                    for (var i = 0; i < selectors.length; i++) {
                        var el = document.querySelector(selectors[i]);
                        anims[selectors[i]] = el ? getComputedStyle(el).animationName : 'MISSING';
                    }
                    var bv = document.getElementById('bootVid');
                    var biImg = document.getElementById('bootOpImg');
                    var enterB = document.getElementById('enterB');
                    var beam = document.querySelector('#bootHero .logo-beam');
                    var mb = document.getElementById('motionBtn');
                    return {
                        bodyClass: document.body.className,
                        anims: anims,
                        enterOpacity: getComputedStyle(enterB).opacity,
                        brandSubOpacity: getComputedStyle(document.querySelector('#bootHero .brand-sub')).opacity,
                        beamDisplay: getComputedStyle(beam).display,
                        vidPaused: bv.paused,
                        vidHasAutoplay: bv.hasAttribute('autoplay'),
                        vidDisplay: getComputedStyle(bv).display,
                        imgDisplay: getComputedStyle(biImg).display,
                        motionBtnPressed: mb.getAttribute('aria-pressed'),
                        motionBtnText: mb.textContent
                    };
                }"""
            )

            self.assertIn("reduced-motion", boot_check["bodyClass"].split())
            for sel, anim_name in boot_check["anims"].items():
                self.assertEqual(anim_name, "none", f"Expected animationName 'none' for {sel}, got {anim_name}")
            self.assertEqual(boot_check["enterOpacity"], "1")
            self.assertEqual(boot_check["brandSubOpacity"], "1")
            self.assertEqual(boot_check["beamDisplay"], "none")
            self.assertTrue(boot_check["vidPaused"])
            self.assertFalse(boot_check["vidHasAutoplay"])
            self.assertEqual(boot_check["vidDisplay"], "none")
            self.assertEqual(boot_check["imgDisplay"], "block")
            self.assertEqual(boot_check["motionBtnPressed"], "true")

            # Idle RAF count over 1.5s on boot must be 0
            boot_rafs = self._measure_raf_over(page, 1500)
            self.assertEqual(boot_rafs, 0, f"Expected 0 RAFs on reduced-motion boot, got {boot_rafs}")

            # Dismiss #bootz immediately without 440ms morph
            page.locator("#enterB").click()
            immediate_gone = page.evaluate("() => !document.getElementById('bootz')")
            self.assertTrue(immediate_gone, "Expected #bootz to be removed immediately in reduced motion")

            # Idle RAF count over 1.5s on HUD must be 0
            hud_rafs = self._measure_raf_over(page, 1500)
            self.assertEqual(hud_rafs, 0, f"Expected 0 RAFs on reduced-motion HUD, got {hud_rafs}")

            # Telemetry update still updates static HUD scope snapshot without starting RAF loop
            scope_updated = page.evaluate(
                """() => {
                    window.__rafCount = 0;
                    updateHudScope([{id: 'FRESH-AP', skey: 'w:11:22', mhz: 2437, sig: -42}]);
                    return {
                        metaText: document.getElementById('scopeMeta').textContent,
                        opPeak: document.getElementById('opPeak').textContent,
                        rafs: window.__rafCount
                    };
                }"""
            )
            self.assertIn("-42 dBm", scope_updated["metaText"])
            self.assertEqual(scope_updated["opPeak"], "-42 dBm")
            self.assertEqual(scope_updated["rafs"], 0)

            # FIELD view also renders static snapshot with 0 idle RAFs
            page.evaluate("setView('field');")
            page.wait_for_timeout(300)
            field_rafs = self._measure_raf_over(page, 1500)
            self.assertEqual(field_rafs, 0, f"Expected 0 RAFs on reduced-motion FIELD, got {field_rafs}")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_manual_motion_toggle_persistence_and_resume(self):
        ctx, page, errors = self._open_page(reduced_motion="no-preference")
        try:
            # Dismiss boot splash
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            # Normal mode: canvas loops are actively running
            active_rafs = self._measure_raf_over(page, 400)
            self.assertGreater(active_rafs, 5, "Expected active RAFs in normal mode")

            # Click #motionBtn to enable reduced motion
            page.locator("#motionBtn").click()
            state_on = page.evaluate(
                """() => {
                    var mb = document.getElementById('motionBtn');
                    return {
                        bodyClass: document.body.className,
                        pressed: mb.getAttribute('aria-pressed'),
                        text: mb.textContent,
                        stored: localStorage.getItem('deck_reduced_motion')
                    };
                }"""
            )
            self.assertIn("reduced-motion", state_on["bodyClass"].split())
            self.assertEqual(state_on["pressed"], "true")
            self.assertEqual(state_on["stored"], "1")

            paused_rafs = self._measure_raf_over(page, 1500)
            self.assertEqual(paused_rafs, 0, f"Expected 0 RAFs after toggling #motionBtn on, got {paused_rafs}")

            # Reload and confirm persistence in localStorage
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#bootz", state="attached", timeout=5000)
            page.wait_for_timeout(300)
            reloaded = page.evaluate(
                """() => ({
                    bodyClass: document.body.className,
                    pressed: document.getElementById('motionBtn').getAttribute('aria-pressed'),
                    vidPaused: document.getElementById('bootVid').paused
                })"""
            )
            self.assertIn("reduced-motion", reloaded["bodyClass"].split())
            self.assertEqual(reloaded["pressed"], "true")
            self.assertTrue(reloaded["vidPaused"])

            # Toggle #motionBtn OFF while still on splash -> bootVid and loops resume
            page.evaluate("document.getElementById('motionBtn').click();")
            page.wait_for_timeout(350)
            resumed = page.evaluate(
                """() => ({
                    bodyClass: document.body.className,
                    pressed: document.getElementById('motionBtn').getAttribute('aria-pressed'),
                    stored: localStorage.getItem('deck_reduced_motion'),
                    vidPaused: document.getElementById('bootVid').paused
                })"""
            )
            self.assertNotIn("reduced-motion", resumed["bodyClass"].split())
            self.assertEqual(resumed["pressed"], "false")
            self.assertEqual(resumed["stored"], "0")
            self.assertFalse(resumed["vidPaused"], "Expected #bootVid to resume when motion re-enabled on splash")

            resumed_rafs = self._measure_raf_over(page, 400)
            self.assertGreater(resumed_rafs, 5, "Expected RAFs to resume after toggling motion back on")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_night_and_scene_transitions_preserve_reduced_motion_and_sleep_suppression(self):
        ctx, page, errors = self._open_page(reduced_motion="no-preference")
        try:
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            # Enter sleep mode with normal motion: #light.alert animation suppressed & RAFs drop to 0
            page.evaluate(
                """() => {
                    document.getElementById('light').className = 'alert';
                    applyScene('sleep');
                }"""
            )
            sleep_state = page.evaluate(
                """() => ({
                    bodyClass: document.body.className,
                    lightAnim: getComputedStyle(document.getElementById('light')).animationName
                })"""
            )
            self.assertIn("sleep", sleep_state["bodyClass"].split())
            self.assertEqual(sleep_state["lightAnim"], "none")
            sleep_rafs = self._measure_raf_over(page, 1500)
            self.assertEqual(sleep_rafs, 0, f"Expected 0 RAFs in sleep mode, got {sleep_rafs}")

            # Leaving sleep mode restores canvas loops when reduced motion is off
            page.evaluate("applyScene('patrol');")
            patrol_rafs = self._measure_raf_over(page, 400)
            self.assertGreater(patrol_rafs, 5, "Expected RAFs to resume after leaving sleep mode")

            # Enable reduced motion, then toggle NIGHT and switch scenes -> reduced-motion preserved
            page.locator("#motionBtn").click()
            page.locator("#nightBtn").click()
            cls_night = page.evaluate("document.body.className.split(' ')")
            self.assertIn("night", cls_night)
            self.assertIn("reduced-motion", cls_night)

            for sc in ("sleep", "hunt", "patrol"):
                page.evaluate("(s) => applyScene(s)", sc)
                cls_sc = page.evaluate("document.body.className.split(' ')")
                self.assertIn("reduced-motion", cls_sc, f"reduced-motion lost in scene {sc}")
                self.assertIn("night", cls_sc, f"night lost in scene {sc}")
                if sc == "sleep":
                    self.assertIn("sleep", cls_sc)
                else:
                    self.assertNotIn("sleep", cls_sc)

            # Still 0 RAFs after returning to patrol while reduced motion is active
            still_paused_rafs = self._measure_raf_over(page, 1500)
            self.assertEqual(still_paused_rafs, 0)
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_dynamic_os_preference_change_and_focus_outline(self):
        ctx, page, errors = self._open_page(reduced_motion="no-preference")
        try:
            page.locator("#enterB").click()
            page.wait_for_function("() => !document.getElementById('bootz')", timeout=3000)

            # Focus #motionBtn and verify visible focus outline
            focus_info = page.evaluate(
                """() => {
                    var mb = document.getElementById('motionBtn');
                    mb.focus();
                    var cs = getComputedStyle(mb);
                    return {
                        focused: document.activeElement === mb,
                        outlineStyle: cs.outlineStyle,
                        outlineWidth: parseFloat(cs.outlineWidth) || 0
                    };
                }"""
            )
            self.assertTrue(focus_info["focused"])
            self.assertEqual(focus_info["outlineStyle"], "solid")
            self.assertGreaterEqual(focus_info["outlineWidth"], 2.0)

            # Dynamically switch OS preference to reduce (no user override stored)
            page.emulate_media(reduced_motion="reduce")
            page.wait_for_timeout(120)
            self.assertIn("reduced-motion", page.evaluate("document.body.className").split())
            self.assertEqual(self._measure_raf_over(page, 800), 0)

            # Dynamically switch OS preference back to no-preference
            page.emulate_media(reduced_motion="no-preference")
            page.wait_for_timeout(120)
            self.assertNotIn("reduced-motion", page.evaluate("document.body.className").split())
            self.assertGreater(self._measure_raf_over(page, 300), 3)

            # Explicit user override takes precedence over subsequent OS changes
            page.locator("#motionBtn").click()
            self.assertIn("reduced-motion", page.evaluate("document.body.className").split())
            page.emulate_media(reduced_motion="reduce")
            page.emulate_media(reduced_motion="no-preference")
            page.wait_for_timeout(120)
            self.assertIn("reduced-motion", page.evaluate("document.body.className").split())
            self.assertEqual(errors, [])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
