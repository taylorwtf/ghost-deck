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
            re.search(r"body\.night[^{]*\{[^}]*filter\s*:", css),
            "body.night must not apply a CSS filter to body, #stage children, or overlays",
        )
        self.assertIsNone(
            re.search(r"sepia\(0\.85\)", css),
            "Legacy four-stage CSS night filter must be removed",
        )
        night_block = re.search(r"body\.night\s*\{([^}]*)\}", css)
        self.assertIsNotNone(night_block, "Expected native body.night CSS custom property block")
        self.assertIn("--accent-cold:", night_block.group(1))
        self.assertIn("--ink-muted:", night_block.group(1))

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
                        self.assertEqual(
                            scroll_info[key],
                            "none",
                            f"Expected zero CSS filter on {key} in native night mode: {scroll_info}",
                        )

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
                        self.assertEqual(metrics["filter"], "none", f"#{oid} should have no CSS filter: {metrics}")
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
                    self.assertEqual(bootz_metrics["filter"], "none")
                    self.assertAlmostEqual(bootz_metrics["top"], 0.0, delta=1.0)
                    self.assertAlmostEqual(bootz_metrics["left"], 0.0, delta=1.0)
                    self.assertAlmostEqual(bootz_metrics["width"], width, delta=1.0)
                    self.assertAlmostEqual(bootz_metrics["height"], height, delta=1.0)

                    # Verify #deckAuthOverlay stays viewport-sized with zero CSS filter in night mode.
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
                    self.assertEqual(auth_metrics["filter"], "none")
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
            self.assertEqual(info["bootzFilter"], "none")
            self.assertEqual(info["bootzBg"], "rgb(0, 0, 0)")
            self.assertAlmostEqual(info["bootzWidth"], 1280.0, delta=1.0)
            self.assertAlmostEqual(info["bootzHeight"], 800.0, delta=1.0)
            self.assertEqual(info["opBlend"], "lighten")
            self.assertNotEqual(info["opDisplay"], "none")
        finally:
            context.close()

    def test_night_mode_persists_across_reload_and_shortcut(self):
        context, page = self._open_deck(1280, 800, dismiss_bootz=True)
        try:
            state0 = page.evaluate(
                """() => ({
                    hasNight: document.body.classList.contains('night'),
                    btnOn: document.getElementById('nightBtn').classList.contains('on'),
                    stored: localStorage.getItem('deck_night')
                })"""
            )
            self.assertFalse(state0["hasNight"])
            self.assertFalse(state0["btnOn"])

            page.click("#nightBtn")
            page.wait_for_timeout(60)
            state1 = page.evaluate(
                """() => ({
                    hasNight: document.body.classList.contains('night'),
                    btnOn: document.getElementById('nightBtn').classList.contains('on'),
                    pressed: document.getElementById('nightBtn').getAttribute('aria-pressed'),
                    stored: localStorage.getItem('deck_night')
                })"""
            )
            self.assertTrue(state1["hasNight"])
            self.assertTrue(state1["btnOn"])
            self.assertEqual(state1["pressed"], "true")
            self.assertEqual(state1["stored"], "true")

            page.reload(wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#main", timeout=10000)
            page.evaluate("() => { var bz = document.getElementById('bootz'); if (bz) bz.style.display = 'none'; }")
            page.wait_for_timeout(80)

            state2 = page.evaluate(
                """() => ({
                    hasNight: document.body.classList.contains('night'),
                    btnOn: document.getElementById('nightBtn').classList.contains('on'),
                    pressed: document.getElementById('nightBtn').getAttribute('aria-pressed'),
                    stored: localStorage.getItem('deck_night')
                })"""
            )
            self.assertTrue(state2["hasNight"])
            self.assertTrue(state2["btnOn"])
            self.assertEqual(state2["pressed"], "true")
            self.assertEqual(state2["stored"], "true")

            # Toggle off with 'n' keyboard shortcut and verify persistence on reload.
            page.keyboard.press("n")
            page.wait_for_timeout(60)
            self.assertEqual(page.evaluate("() => localStorage.getItem('deck_night')"), "false")
            self.assertFalse(page.evaluate("() => document.body.classList.contains('night')"))

            page.reload(wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#main", timeout=10000)
            self.assertFalse(page.evaluate("() => document.body.classList.contains('night')"))
            self.assertFalse(page.evaluate("() => document.getElementById('nightBtn').classList.contains('on')"))
        finally:
            context.close()

    def test_night_mode_dim_ink_luminance_and_lock_contrast(self):
        context, page = self._open_deck(1280, 800, dismiss_bootz=True)
        try:
            def rel_lum(rgb):
                def ch(v):
                    s = v / 255.0
                    return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
                return 0.2126 * ch(rgb[0]) + 0.7152 * ch(rgb[1]) + 0.0722 * ch(rgb[2])

            def parse_rgb(css_color):
                m = re.match(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", css_color)
                self.assertIsNotNone(m, f"Unexpected color format: {css_color}")
                return (int(m.group(1)), int(m.group(2)), int(m.group(3)))

            def sample_inks():
                return page.evaluate(
                    """() => {
                        var probe = document.createElement('span');
                        probe.style.color = 'var(--ink-muted)';
                        document.body.appendChild(probe);
                        var mutedColor = getComputedStyle(probe).color;
                        probe.remove();

                        var dimProbe = document.createElement('span');
                        dimProbe.className = 'dim';
                        document.body.appendChild(dimProbe);
                        var dimColor = getComputedStyle(dimProbe).color;
                        dimProbe.remove();

                        return { muted: mutedColor, dim: dimColor };
                    }"""
                )

            day_inks = sample_inks()
            page.click("#nightBtn")
            page.wait_for_timeout(80)
            night_inks = sample_inks()

            self.assertLessEqual(
                rel_lum(parse_rgb(night_inks["muted"])),
                rel_lum(parse_rgb(day_inks["muted"])),
                f"Night --ink-muted should not brighten: day={day_inks['muted']} night={night_inks['muted']}",
            )
            self.assertLessEqual(
                rel_lum(parse_rgb(night_inks["dim"])),
                rel_lum(parse_rgb(day_inks["dim"])),
                f"Night .dim should not brighten: day={day_inks['dim']} night={night_inks['dim']}",
            )

            # Inject watched + active emitters into #hudScopeC and sample composited [LOCK] callout contrast.
            lock_sample = page.evaluate(
                """() => {
                    WATCH = { 'w:aa:bb:cc:dd:ee:01': 1 };
                    HUD_CONS = [
                        { type: 'wifi', id: 'TARGET_ALPHA', mhz: 2437, sig: -42, skey: 'w:aa:bb:cc:dd:ee:01', freq: '2437 MHz' },
                        { type: 'wifi', id: 'NEIGHBOR_5G', mhz: 5180, sig: -64, skey: 'w:aa:bb:cc:dd:ee:02', freq: '5180 MHz' }
                    ];
                    hudScopeLoop();
                    var c = document.getElementById('hudScopeC');
                    var ctx = c.getContext('2d');
                    var img = ctx.getImageData(0, 28, c.width, 32).data;
                    // Target lock background is #a81524 (168,21,36); collect matching box pixels and brightest text pixels inside the box.
                    var minX = c.width, maxX = -1, bgCount = 0;
                    for (var y = 0; y < 32; y++) {
                        for (var x = 0; x < c.width; x++) {
                            var idx = (y * c.width + x) * 4;
                            var r = img[idx], g = img[idx + 1], b = img[idx + 2];
                            if (Math.abs(r - 168) <= 3 && Math.abs(g - 21) <= 3 && Math.abs(b - 36) <= 3) {
                                if (x < minX) minX = x;
                                if (x > maxX) maxX = x;
                                bgCount++;
                            }
                        }
                    }
                    var bestLum = -1, bestRgb = null;
                    if (maxX > minX + 20) {
                        for (var y2 = 4; y2 < 26; y2++) {
                            for (var x2 = minX + 4; x2 < maxX - 4; x2++) {
                                var i2 = (y2 * c.width + x2) * 4;
                                var r2 = img[i2], g2 = img[i2 + 1], b2 = img[i2 + 2];
                                var lum = 0.2126 * r2 + 0.7152 * g2 + 0.0722 * b2;
                                if (lum > bestLum) {
                                    bestLum = lum;
                                    bestRgb = [r2, g2, b2];
                                }
                            }
                        }
                    }
                    return { bgCount: bgCount, bgRgb: [168, 21, 36], fgRgb: bestRgb, boxWidth: maxX - minX };
                }"""
            )
            self.assertGreater(lock_sample["bgCount"], 1000, f"Expected rendered [LOCK] box pixels: {lock_sample}")
            self.assertIsNotNone(lock_sample["fgRgb"], f"Expected [LOCK] text pixels: {lock_sample}")
            l_bg = rel_lum(lock_sample["bgRgb"])
            l_fg = rel_lum(lock_sample["fgRgb"])
            contrast = (max(l_bg, l_fg) + 0.05) / (min(l_bg, l_fg) + 0.05)
            self.assertGreaterEqual(
                contrast,
                4.5,
                f"Expected Night Mode [LOCK] WCAG AA contrast >= 4.5:1, got {contrast:.2f}:1 ({lock_sample})",
            )
        finally:
            context.close()

    def test_night_mode_raf_frame_time_no_regression(self):
        context, page = self._open_deck(1280, 800, dismiss_bootz=True)
        try:
            page.evaluate(
                """() => {
                    WATCH = { 'w:aa:bb:cc:dd:ee:01': 1 };
                    HUD_CONS = [
                        { type: 'wifi', id: 'TARGET_ALPHA', mhz: 2437, sig: -42, skey: 'w:aa:bb:cc:dd:ee:01', freq: '2437 MHz' },
                        { type: 'lte', id: 'PCI 142', mhz: 739, sig: -68, skey: 'l:142', freq: 'B12 739 MHz' },
                        { type: 'wifi', id: 'MESH_5G', mhz: 5240, sig: -55, skey: 'w:aa:bb:cc:dd:ee:03', freq: '5240 MHz' }
                    ];
                }"""
            )
            measure_js = """() => new Promise(resolve => {
                var times = [];
                var last = 0;
                function step(ts) {
                    if (last) times.push(ts - last);
                    last = ts;
                    if (times.length >= 35) {
                        times.sort((a, b) => a - b);
                        resolve(times[Math.floor(times.length / 2)]);
                    } else {
                        requestAnimationFrame(step);
                    }
                }
                requestAnimationFrame(step);
            })"""
            day_p50 = page.evaluate(measure_js)
            page.click("#nightBtn")
            page.wait_for_timeout(100)
            night_p50 = page.evaluate(measure_js)
            self.assertLessEqual(
                night_p50,
                day_p50 * 1.15,
                f"Expected Night Mode median RAF ({night_p50:.2f} ms) within 15% of daytime ({day_p50:.2f} ms)",
            )
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
