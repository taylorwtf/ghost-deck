#!/usr/bin/env python3
"""Static and Playwright regression tests for reduced-motion rules, #motionBtn toggle, and sleep loop gating."""

import os
import re
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


class TestReducedMotionStaticGuardrails(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.index_html = fh.read()
        with open(AMAP_JS, "r", encoding="utf-8") as fh:
            cls.amap_js = fh.read()

    def test_css_has_prefers_reduced_motion_and_class_fallbacks(self):
        self.assertIn("@media (prefers-reduced-motion:reduce)", self.index_html)
        self.assertIn("body.reduce-motion #light.alert", self.index_html)
        self.assertIn("body.reduce-motion #bootOpImg", self.index_html)
        self.assertIn("body.reduce-motion #bootz .bootbar i.scan", self.index_html)
        self.assertIn("body.sleep .pulse,body.sleep #light.alert{animation:none;opacity:1}", self.index_html)

        self.assertIn("@media (prefers-reduced-motion:reduce)", self.amap_js)
        self.assertIn(".amap.reduce-motion .hermes.st-listening .hdot{animation:none;opacity:1}", self.amap_js)

    def test_no_post_chrome_56_selectors_in_reduced_motion_rules(self):
        self.assertNotIn(":is(", self.index_html)
        self.assertNotIn(":is(", self.amap_js)

    def test_motion_button_markup_and_strict_es5_helpers(self):
        self.assertIn('<button type="button" class="tb" id="motionBtn" aria-pressed="false">MOTION</button>', self.index_html)
        start = self.index_html.index("function loadReduceMotion()")
        end = self.index_html.index('document.addEventListener("keydown"', start)
        snippet = self.index_html[start:end]
        for pattern, label in (
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ):
            self.assertIsNone(re.search(pattern, snippet), f"Non-ES5 syntax in motion helpers ({label})")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestReducedMotionAndSleepBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "reduced-motion-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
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
        deck_server.AUTH_TOKEN = cls._orig_token

    def _install_deck_stubs(self, page):
        page.route(
            "**/api/**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=(
                    '{"t0":1700000000,"t1":1700086400,"mins":1440,"keys":'
                    '[{"k":"w:aa:bb:cc:dd:ee:01","kind":"wifi","mhz":2437,"label":"TEST-AP","row":"' + ("S" * 1440) + '"}],'
                    '"evts":[{"t":1700086300,"mhz":2437}],"watch":["w:aa:bb:cc:dd:ee:01"]}'
                    if "/api/field" in route.request.url
                    else (
                        '{"items":[],"active":{"name":"RECON01","portrait":"","video":"","source":"local"},"grok_ready":false}'
                        if "/api/operator/list" in route.request.url
                        else '{"state":{"wifi":{"ok":true}},"wifi":[{"bssid":"aa:bb:cc:dd:ee:01","ssid":"TEST-AP","mhz":2437,"rssi":-55}],"watchdog":{"alerts":[]}}'
                    )
                ),
            ),
        )
        page.route("**/ham/**", lambda route: route.fulfill(status=200, content_type="application/json", body="[]"))

    def _dismiss_boot(self, page):
        page.evaluate(
            """() => {
                var eb = document.getElementById('enterB');
                if (eb) eb.click();
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
            }"""
        )
        page.wait_for_timeout(80)

    def _count_raf_callbacks(self, page, window_ms=500):
        return page.evaluate(
            """(ms) => new Promise((resolve) => {
                var orig = window.requestAnimationFrame;
                var count = 0;
                window.requestAnimationFrame = function(cb) {
                    return orig.call(window, function(ts) {
                        count++;
                        return cb(ts);
                    });
                };
                setTimeout(function() {
                    window.requestAnimationFrame = orig;
                    resolve(count);
                }, ms);
            })""",
            window_ms,
        )

    def test_prefers_reduced_motion_css_rules_and_stopped_animations_on_deck_and_map(self):
        ctx = self.browser.new_context(
            viewport={"width": 960, "height": 600},
            reduced_motion="reduce",
        )
        try:
            page = ctx.new_page()
            self._install_deck_stubs(page)
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#bootz", timeout=10000)

            deck_res = page.evaluate(
                """() => {
                    var hasRule = false;
                    for (var i = 0; i < document.styleSheets.length; i++) {
                        try {
                            var rules = document.styleSheets[i].cssRules || [];
                            for (var j = 0; j < rules.length; j++) {
                                if (rules[j].conditionText && rules[j].conditionText.indexOf('prefers-reduced-motion') !== -1) {
                                    hasRule = true;
                                }
                            }
                        } catch (e) {}
                    }
                    var light = document.getElementById('light');
                    light.classList.add('alert');
                    var bootOp = document.getElementById('bootOpImg');
                    var scanBar = document.querySelector('#bootz .bootbar i');
                    if (scanBar) scanBar.classList.add('scan');
                    var lightCs = getComputedStyle(light);
                    return {
                        hasRule: hasRule,
                        lightAnim: lightCs.animationName,
                        lightBg: lightCs.backgroundColor,
                        bootOpAnim: bootOp ? getComputedStyle(bootOp).animationName : null,
                        scanAnim: scanBar ? getComputedStyle(scanBar).animationName : null,
                        enterOpacity: getComputedStyle(document.getElementById('enterB')).opacity,
                    };
                }"""
            )
            self.assertTrue(deck_res["hasRule"], "Expected @media (prefers-reduced-motion: reduce) on /")
            self.assertEqual(deck_res["lightAnim"], "none")
            self.assertEqual(deck_res["lightBg"], "rgb(226, 27, 121)")
            self.assertEqual(deck_res["bootOpAnim"], "none")
            self.assertEqual(deck_res["scanAnim"], "none")
            self.assertEqual(deck_res["enterOpacity"], "1")

            map_page = ctx.new_page()
            self._install_deck_stubs(map_page)
            map_page.goto(f"{self.base_url}/map/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            map_page.wait_for_selector(".amap #bHermes", timeout=10000)
            map_res = map_page.evaluate(
                """() => {
                    var hasRule = false;
                    for (var i = 0; i < document.styleSheets.length; i++) {
                        try {
                            var rules = document.styleSheets[i].cssRules || [];
                            for (var j = 0; j < rules.length; j++) {
                                if (rules[j].conditionText && rules[j].conditionText.indexOf('prefers-reduced-motion') !== -1) {
                                    hasRule = true;
                                }
                            }
                        } catch (e) {}
                    }
                    var hb = document.querySelector('.amap #bHermes');
                    hb.classList.add('st-listening');
                    var dot = hb.querySelector('.hdot');
                    var cs = getComputedStyle(dot);
                    return {
                        hasRule: hasRule,
                        dotAnim: cs.animationName,
                        dotBg: cs.backgroundColor,
                    };
                }"""
            )
            self.assertTrue(map_res["hasRule"], "Expected @media (prefers-reduced-motion: reduce) on /map/")
            self.assertEqual(map_res["dotAnim"], "none")
            self.assertEqual(map_res["dotBg"], "rgb(255, 200, 94)")
        finally:
            ctx.close()

    def test_sleep_and_hidden_fire_zero_raf_and_stop_alert_pulse(self):
        ctx = self.browser.new_context(viewport={"width": 960, "height": 600}, reduced_motion="no-preference")
        try:
            page = ctx.new_page()
            self._install_deck_stubs(page)
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#motionBtn", timeout=10000)
            self._dismiss_boot(page)

            # Confirm normal mode runs rAF loops
            active_count = self._count_raf_callbacks(page, 250)
            self.assertGreater(active_count, 5, "Expected active rAF callbacks in normal mode")

            # Enter sleep mode via applyScene('sleep')
            alert_anim = page.evaluate(
                """() => {
                    document.getElementById('light').classList.add('alert');
                    applyScene('sleep');
                    return getComputedStyle(document.getElementById('light')).animationName;
                }"""
            )
            self.assertEqual(alert_anim, "none")
            page.wait_for_timeout(50)
            sleep_count = self._count_raf_callbacks(page, 500)
            self.assertEqual(sleep_count, 0, f"Expected 0 rAF callbacks during sleep, got {sleep_count}")

            # Wake from sleep -> immediate redraw and rAF resumes
            woke_frames_before = page.evaluate("() => HUD_FRM")
            page.evaluate("() => applyScene('patrol')")
            woke_frames_after = page.evaluate("() => HUD_FRM")
            self.assertGreater(woke_frames_after, woke_frames_before, "Expected immediate redraw on wake from sleep")
            resumed_count = self._count_raf_callbacks(page, 250)
            self.assertGreater(resumed_count, 5, "Expected rAF loops to resume after waking from sleep")

            # Simulate document.hidden = true + visibilitychange
            page.evaluate(
                """() => {
                    Object.defineProperty(document, 'hidden', { configurable: true, get: function() { return true; } });
                    document.dispatchEvent(new Event('visibilitychange'));
                }"""
            )
            page.wait_for_timeout(50)
            hidden_count = self._count_raf_callbacks(page, 500)
            self.assertEqual(hidden_count, 0, f"Expected 0 rAF callbacks when document.hidden, got {hidden_count}")
        finally:
            ctx.close()

    def test_motion_button_toggle_persistence_and_resume(self):
        ctx = self.browser.new_context(viewport={"width": 960, "height": 600}, reduced_motion="no-preference")
        try:
            page = ctx.new_page()
            self._install_deck_stubs(page)
            page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#motionBtn", timeout=10000)
            self._dismiss_boot(page)

            self.assertEqual(page.get_attribute("#motionBtn", "aria-pressed"), "false")

            # Activate #motionBtn
            page.click("#motionBtn")
            self.assertEqual(page.get_attribute("#motionBtn", "aria-pressed"), "true")
            self.assertTrue(page.evaluate("() => document.body.classList.contains('reduce-motion')"))
            self.assertEqual(page.evaluate("() => localStorage.getItem('deck_reduce_motion')"), "true")

            page.wait_for_timeout(50)
            paused_hud_raf = self._count_raf_callbacks(page, 500)
            self.assertEqual(paused_hud_raf, 0, f"Expected 0 HUD rAF callbacks when #motionBtn active, got {paused_hud_raf}")

            # Switch to field view while paused -> static draw, 0 continuous rAF
            page.evaluate("() => setView('field')")
            page.wait_for_timeout(150)
            paused_field_raf = self._count_raf_callbacks(page, 500)
            self.assertEqual(paused_field_raf, 0, f"Expected 0 field rAF callbacks when #motionBtn active, got {paused_field_raf}")

            # Reload / -> preference persists
            page.reload(wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#motionBtn", timeout=10000)
            self._dismiss_boot(page)
            self.assertEqual(page.get_attribute("#motionBtn", "aria-pressed"), "true")
            self.assertTrue(page.evaluate("() => document.body.classList.contains('reduce-motion')"))

            # Verify /map/ honors deck_reduce_motion from localStorage
            map_page = ctx.new_page()
            self._install_deck_stubs(map_page)
            map_page.goto(f"{self.base_url}/map/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
            map_page.wait_for_selector(".amap #bHermes", timeout=10000)
            map_state = map_page.evaluate(
                """() => {
                    var wrap = document.querySelector('.amap');
                    var hb = document.querySelector('.amap #bHermes');
                    hb.classList.add('st-listening');
                    return {
                        hasClass: wrap.classList.contains('reduce-motion'),
                        dotAnim: getComputedStyle(hb.querySelector('.hdot')).animationName,
                    };
                }"""
            )
            self.assertTrue(map_state["hasClass"], "Expected .amap.reduce-motion from deck_reduce_motion")
            self.assertEqual(map_state["dotAnim"], "none")
            map_page.close()

            # Deactivate #motionBtn -> immediate redraw and loops resume
            frames_before = page.evaluate("() => HUD_FRM")
            page.click("#motionBtn")
            self.assertEqual(page.get_attribute("#motionBtn", "aria-pressed"), "false")
            self.assertEqual(page.evaluate("() => localStorage.getItem('deck_reduce_motion')"), "false")
            frames_after = page.evaluate("() => HUD_FRM")
            self.assertGreater(frames_after, frames_before, "Expected immediate redraw on motion resume")
            resumed_raf = self._count_raf_callbacks(page, 250)
            self.assertGreater(resumed_raf, 5, "Expected rAF callbacks to resume after deactivating #motionBtn")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
