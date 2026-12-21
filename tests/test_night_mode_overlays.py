#!/usr/bin/env python3
"""Playwright regression tests for night mode fixed-overlay anchoring and body class toggling."""

import os
import re
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None


class TestNightModeStaticRules(unittest.TestCase):
    def test_night_filter_is_scoped_off_body(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(style_match, "Expected <style> block in deck/index.html")
        css = style_match.group(1)
        self.assertIsNone(
            re.search(r"body\.night\s*\{[^}]*filter\s*:", css),
            "body.night must not apply a CSS filter directly to body",
        )
        self.assertRegex(
            css,
            r"body\.night\s+#stage\s*>\s*\*\s*,\s*body\.night\s+#deckAuthOverlay\s*\{[^}]*filter\s*:\s*sepia\(0\.85\)\s+hue-rotate\(-35deg\)\s+saturate\(2\.2\)\s+brightness\(0\.9\)",
        )

    def test_body_class_updates_use_classlist_toggle(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn(
            "document.body.className=",
            html,
            "Handlers should use document.body.classList.toggle instead of overwriting document.body.className",
        )
        self.assertIn('document.body.classList.toggle("night",NIGHT)', html)
        self.assertIn('document.body.classList.toggle("sleep",sc==="sleep")', html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestNightModeOverlaysAndBodyClasses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "night-mode-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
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

    def _open_deck(self, width, height, dismiss_bootz=True):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#main", timeout=10000)
        if dismiss_bootz:
            page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    if (bz) bz.style.display = 'none';
                }"""
            )
        page.wait_for_timeout(120)
        return context, page

    def test_fixed_overlays_stay_anchored_on_scrolled_viewports_in_night_mode(self):
        cases = (
            (1024, 768, 600),
            (390, 844, 560),
        )
        for width, height, target_scroll in cases:
            context, page = self._open_deck(width, height, dismiss_bootz=True)
            try:
                with self.subTest(viewport=f"{width}x{height}"):
                    # Enable night mode via the real #nightBtn click handler.
                    page.click("#nightBtn")
                    page.wait_for_timeout(80)

                    # Scroll down far enough that a body-filter containing block would push overlays off-screen.
                    scroll_info = page.evaluate(
                        """(y) => {
                            window.scrollTo(0, y);
                            return {
                                scrollY: window.scrollY,
                                docScrollH: document.documentElement.scrollHeight,
                                innerHeight: window.innerHeight,
                                bodyFilter: getComputedStyle(document.body).filter,
                                stageFilter: getComputedStyle(document.getElementById('stage')).filter,
                                topFilter: getComputedStyle(document.getElementById('top')).filter,
                                workspaceFilter: getComputedStyle(document.getElementById('workspace')).filter,
                                footFilter: getComputedStyle(document.getElementById('foot')).filter
                            };
                        }""",
                        target_scroll,
                    )
                    self.assertGreater(
                        scroll_info["scrollY"],
                        100,
                        f"Expected scrolled viewport at {width}x{height}: {scroll_info}",
                    )
                    self.assertEqual(scroll_info["bodyFilter"], "none")
                    self.assertEqual(scroll_info["stageFilter"], "none")
                    for key in ("topFilter", "workspaceFilter", "footFilter"):
                        self.assertIn("sepia", scroll_info[key])
                        self.assertIn("hue-rotate", scroll_info[key])

                    # Verify each .ovl fixed overlay stays anchored near top: 16px inside the viewport.
                    for oid in ("pal", "drawer", "opDrawer", "rep"):
                        metrics = page.evaluate(
                            """(id) => {
                                var el = document.getElementById(id);
                                el.style.display = 'block';
                                var r = el.getBoundingClientRect();
                                var cs = getComputedStyle(el);
                                var out = {
                                    position: cs.position,
                                    filter: cs.filter,
                                    top: r.top,
                                    bottom: r.bottom,
                                    left: r.left,
                                    right: r.right,
                                    width: r.width,
                                    height: r.height,
                                    vw: window.innerWidth,
                                    vh: window.innerHeight
                                };
                                el.style.display = 'none';
                                return out;
                            }""",
                            oid,
                        )
                        self.assertEqual(metrics["position"], "fixed", f"#{oid} should be fixed: {metrics}")
                        self.assertIn("sepia", metrics["filter"], f"#{oid} missing night filter: {metrics}")
                        self.assertAlmostEqual(
                            metrics["top"],
                            16.0,
                            delta=1.0,
                            msg=f"#{oid} shifted vertically at {width}x{height}: {metrics}",
                        )
                        self.assertGreaterEqual(metrics["left"], 0.0)
                        self.assertLessEqual(metrics["right"], width + 0.5)
                        self.assertLessEqual(metrics["bottom"], height + 0.5)

                    # Verify #bootz stays viewport-sized instead of stretching to full body height.
                    bootz_metrics = page.evaluate(
                        """() => {
                            var bz = document.getElementById('bootz');
                            bz.style.display = '';
                            var r = bz.getBoundingClientRect();
                            var cs = getComputedStyle(bz);
                            var out = {
                                position: cs.position,
                                filter: cs.filter,
                                top: r.top,
                                left: r.left,
                                width: r.width,
                                height: r.height,
                                vw: window.innerWidth,
                                vh: window.innerHeight
                            };
                            bz.style.display = 'none';
                            return out;
                        }"""
                    )
                    self.assertEqual(bootz_metrics["position"], "fixed")
                    self.assertIn("sepia", bootz_metrics["filter"])
                    self.assertAlmostEqual(bootz_metrics["top"], 0.0, delta=1.0)
                    self.assertAlmostEqual(bootz_metrics["left"], 0.0, delta=1.0)
                    self.assertAlmostEqual(bootz_metrics["width"], width, delta=1.0)
                    self.assertAlmostEqual(bootz_metrics["height"], height, delta=1.0)

                    # Verify #deckAuthOverlay stays viewport-sized and tinted in night mode.
                    auth_metrics = page.evaluate(
                        """() => {
                            window.showDeckAuthPrompt('AUTH TEST');
                            var ov = document.getElementById('deckAuthOverlay');
                            var r = ov.getBoundingClientRect();
                            var cs = getComputedStyle(ov);
                            return {
                                position: cs.position,
                                filter: cs.filter,
                                top: r.top,
                                left: r.left,
                                width: r.width,
                                height: r.height
                            };
                        }"""
                    )
                    self.assertEqual(auth_metrics["position"], "fixed")
                    self.assertIn("sepia", auth_metrics["filter"])
                    self.assertAlmostEqual(auth_metrics["top"], 0.0, delta=1.0)
                    self.assertAlmostEqual(auth_metrics["left"], 0.0, delta=1.0)
                    self.assertAlmostEqual(auth_metrics["width"], width, delta=1.0)
                    self.assertAlmostEqual(auth_metrics["height"], height, delta=1.0)
            finally:
                context.close()

    def test_night_and_sleep_body_classes_toggle_independently(self):
        context, page = self._open_deck(1024, 768, dismiss_bootz=True)
        try:
            def body_classes():
                return set(page.evaluate("() => Array.from(document.body.classList)"))

            self.assertNotIn("night", body_classes())
            self.assertNotIn("sleep", body_classes())

            # Activate sleep scene -> sleep set, night absent.
            page.evaluate('() => applyScene("sleep")')
            self.assertEqual(body_classes(), {"sleep"})

            # Toggle night on -> both sleep and night present.
            page.click("#nightBtn")
            self.assertEqual(body_classes(), {"sleep", "night"})

            # Toggle night off -> sleep preserved, night removed.
            page.click("#nightBtn")
            self.assertEqual(body_classes(), {"sleep"})

            # Toggle night on again -> both sleep and night present.
            page.click("#nightBtn")
            self.assertEqual(body_classes(), {"sleep", "night"})

            # Switch from sleep to hunt -> sleep removed, night preserved.
            page.evaluate('() => applyScene("hunt")')
            self.assertEqual(body_classes(), {"night"})

            # Switch to patrol -> sleep stays absent, night preserved.
            page.evaluate('() => applyScene("patrol")')
            self.assertEqual(body_classes(), {"night"})

            # Switch back to sleep -> both sleep and night present.
            page.evaluate('() => applyScene("sleep")')
            self.assertEqual(body_classes(), {"sleep", "night"})

            # Switch to patrol, then toggle night off -> both cleared.
            page.evaluate('() => applyScene("patrol")')
            page.click("#nightBtn")
            self.assertEqual(body_classes(), set())
        finally:
            context.close()

    def test_desktop_bootz_op_stage_blend_mode_in_night_mode(self):
        context, page = self._open_deck(1280, 800, dismiss_bootz=False)
        try:
            page.evaluate('() => document.body.classList.add("night")')
            page.wait_for_timeout(80)
            info = page.evaluate(
                """() => {
                    var bz = document.getElementById('bootz');
                    var op = document.getElementById('bootOpStage');
                    var bzr = bz.getBoundingClientRect();
                    var bzcs = getComputedStyle(bz);
                    var opcs = getComputedStyle(op);
                    return {
                        bodyFilter: getComputedStyle(document.body).filter,
                        bootzFilter: bzcs.filter,
                        bootzBg: bzcs.backgroundColor,
                        bootzHeight: bzr.height,
                        bootzWidth: bzr.width,
                        opBlend: opcs.mixBlendMode,
                        opDisplay: opcs.display
                    };
                }"""
            )
            self.assertEqual(info["bodyFilter"], "none")
            self.assertIn("sepia", info["bootzFilter"])
            self.assertEqual(info["bootzBg"], "rgb(0, 0, 0)")
            self.assertAlmostEqual(info["bootzWidth"], 1280.0, delta=1.0)
            self.assertAlmostEqual(info["bootzHeight"], 800.0, delta=1.0)
            self.assertEqual(info["opBlend"], "lighten")
            self.assertNotEqual(info["opDisplay"], "none")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
