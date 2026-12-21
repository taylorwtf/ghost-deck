"""Static Chrome 56 CSS guards and Playwright tests for AMap slide-over tray drawer and compact mobile header."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 1",
                        "brightness": 190,
                        "supported_color_modes": ["hs"],
                        "hs_color": [35, 45],
                    },
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Kitchen 1",
                        "brightness": 150,
                        "supported_color_modes": ["brightness"],
                    },
                },
                {
                    "entity_id": "light.bedroom_be1",
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Bed 1",
                        "supported_color_modes": ["brightness"],
                    },
                },
            ]
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


class TestAmapDrawerAndMobileHeaderStaticGuards(unittest.TestCase):
    def _read_amap_style_and_skeleton(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        style_m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        skel_m = re.search(r"const SKELETON = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(style_m)
        self.assertIsNotNone(skel_m)
        css = re.sub(r"\$\{[^}]+\}", "VAR", style_m.group(1))
        return css, skel_m.group(1)

    def test_tray_toggle_and_close_markup(self):
        _, skel = self._read_amap_style_and_skeleton()
        self.assertRegex(
            skel,
            r'<button\s+id="bTray"\s+type="button"\s+aria-controls="aside"\s+aria-expanded="false"',
        )
        self.assertIn('id="trayScrim"', skel)
        self.assertRegex(skel, r'<button\s+id="bTrayClose"\s+type="button"')

    def test_drawer_and_mobile_header_css_chrome56_compatible(self):
        css, _ = self._read_amap_style_and_skeleton()
        for media_pat in (
            r"@media\s*\(max-width:1100px\)\{(.*?)\n\}",
            r"@media\s*\(max-width:600px\)\{(.*?)\n\}",
        ):
            m = re.search(media_pat, css, re.DOTALL)
            self.assertIsNotNone(m, f"Expected media block matching {media_pat}")
            block = m.group(1)
            for forbidden_pat, label in (
                (r"(?<![a-zA-Z-])inset\s*:", "CSS inset"),
                (r"(?<![a-zA-Z-])gap\s*:", "CSS gap"),
                (r"(?<![a-zA-Z-])min\s*\(", "CSS min()"),
                (r"\bclamp\s*\(", "CSS clamp()"),
            ):
                self.assertIsNone(
                    re.search(forbidden_pat, block),
                    f"Chrome 56 incompatible {label} found in {media_pat}: {block}",
                )


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapTrayDrawerAndMobileHeaderBrowser(unittest.TestCase):
    DRAWER_VIEWPORTS = (
        (1024, 600),
        (960, 600),
        (600, 960),
        (360, 640),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_drawer_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-tray-drawer"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"

        cls.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.deck_thread = threading.Thread(target=cls.deck_srv.serve_forever, daemon=True)
        cls.deck_thread.start()

        cls.base_url = f"http://127.0.0.1:{cls.deck_srv.server_port}"

        cls.pw = sync_playwright().start()
        chrome_path = "/usr/bin/google-chrome"
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists(chrome_path):
            launch_kwargs["executable_path"] = chrome_path
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.deck_srv.shutdown()
        cls.deck_srv.server_close()
        cls.mock_ha.shutdown()
        cls.mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = cls.orig_token_file
        deck_server.HA_URL = cls.orig_ha_url
        deck_server.AUTH_TOKEN = cls.orig_auth_token
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_map(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        console_errors = []
        page_errors = []
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_selector("#tray .item[data-light]", state="attached")
        return context, page, console_errors, page_errors

    def _drawer_state(self, page):
        return page.evaluate(
            """() => {
                const amap = document.querySelector('.amap');
                const btn = document.getElementById('bTray');
                const closeBtn = document.getElementById('bTrayClose');
                const aside = document.getElementById('aside');
                const tray = document.getElementById('tray');
                const svg = document.getElementById('svg');
                const btnRect = btn.getBoundingClientRect();
                const closeRect = closeBtn.getBoundingClientRect();
                const asideRect = aside.getBoundingClientRect();
                const asideCs = getComputedStyle(aside);
                const btnCs = getComputedStyle(btn);
                return {
                    trayOpenClass: amap.classList.contains('tray-open'),
                    ariaExpanded: btn.getAttribute('aria-expanded'),
                    ariaControls: btn.getAttribute('aria-controls'),
                    btnDisplay: btnCs.display,
                    btnWidth: btnRect.width,
                    btnHeight: btnRect.height,
                    closeWidth: closeRect.width,
                    closeHeight: closeRect.height,
                    asideVisibility: asideCs.visibility,
                    asideLeft: asideRect.left,
                    asideRight: asideRect.right,
                    asideWidth: asideRect.width,
                    trayItems: tray.querySelectorAll('.item[data-light]').length,
                    totalLights: window.amap.core.L.lights.length,
                    viewBox: svg.getAttribute('viewBox'),
                    docScrollW: document.documentElement.scrollWidth,
                };
            }"""
        )

    def test_tray_drawer_open_close_and_preserve_zoom_across_drawer_viewports(self):
        for width, height in self.DRAWER_VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    # Set a custom pan/zoom viewBox before opening the drawer
                    custom_vb = page.evaluate(
                        """() => {
                            const core = window.amap.core;
                            core.VB = { x: 180, y: 90, w: 820, h: 498 };
                            core.applyVB();
                            return document.getElementById('svg').getAttribute('viewBox');
                        }"""
                    )

                    initial = self._drawer_state(page)
                    self.assertIn(initial["btnDisplay"], ("flex", "inline-flex"))
                    self.assertEqual(initial["ariaControls"], "aside")
                    self.assertEqual(initial["ariaExpanded"], "false")
                    self.assertFalse(initial["trayOpenClass"])
                    self.assertEqual(initial["asideVisibility"], "hidden")
                    self.assertGreaterEqual(initial["btnWidth"], 32.0)
                    self.assertGreaterEqual(initial["btnHeight"], 32.0)
                    self.assertLessEqual(initial["docScrollW"], width + 0.5)

                    # 1. Open via #bTray button
                    page.click("#bTray")
                    page.wait_for_function(
                        "() => document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'visible'"
                    )
                    page.wait_for_timeout(260)
                    opened = self._drawer_state(page)
                    self.assertTrue(opened["trayOpenClass"])
                    self.assertEqual(opened["ariaExpanded"], "true")
                    self.assertEqual(opened["asideVisibility"], "visible")
                    self.assertLessEqual(opened["asideRight"], width + 1.0)
                    self.assertGreaterEqual(opened["asideLeft"], 0.0)
                    self.assertEqual(opened["trayItems"], opened["totalLights"])
                    self.assertGreater(opened["trayItems"], 0)
                    self.assertGreaterEqual(opened["closeWidth"], 32.0)
                    self.assertGreaterEqual(opened["closeHeight"], 32.0)
                    self.assertEqual(opened["viewBox"], custom_vb)
                    self.assertLessEqual(opened["docScrollW"], width + 0.5)

                    # 2. Close via #bTrayClose button
                    page.click("#bTrayClose")
                    page.wait_for_function(
                        "() => !document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'hidden'"
                    )
                    closed_btn = self._drawer_state(page)
                    self.assertFalse(closed_btn["trayOpenClass"])
                    self.assertEqual(closed_btn["ariaExpanded"], "false")
                    self.assertEqual(closed_btn["asideVisibility"], "hidden")
                    self.assertEqual(closed_btn["viewBox"], custom_vb)

                    # 3. Re-open and close via #trayScrim click
                    page.click("#bTray")
                    page.wait_for_function(
                        "() => document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'visible'"
                    )
                    page.click("#trayScrim", position={"x": 16, "y": 40})
                    page.wait_for_function(
                        "() => !document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'hidden'"
                    )
                    closed_scrim = self._drawer_state(page)
                    self.assertFalse(closed_scrim["trayOpenClass"])
                    self.assertEqual(closed_scrim["ariaExpanded"], "false")

                    # 4. Re-open and close via Escape key
                    page.click("#bTray")
                    page.wait_for_function(
                        "() => document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'visible'"
                    )
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => !document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'hidden'"
                    )
                    closed_esc = self._drawer_state(page)
                    self.assertFalse(closed_esc["trayOpenClass"])
                    self.assertEqual(closed_esc["ariaExpanded"], "false")

                    # 5. Re-open and tap a light item -> opens #sheet and closes drawer
                    page.click("#bTray")
                    page.wait_for_function(
                        "() => document.querySelector('.amap').classList.contains('tray-open') && getComputedStyle(document.getElementById('aside')).visibility === 'visible'"
                    )
                    page.click('#tray .item[data-light="light.living_room_lr1"]')
                    page.wait_for_function(
                        "() => !document.querySelector('.amap').classList.contains('tray-open') && document.getElementById('sheet').classList.contains('show')"
                    )
                    after_pick = self._drawer_state(page)
                    sheet_open = page.evaluate("() => document.getElementById('sheet').classList.contains('show')")
                    self.assertFalse(after_pick["trayOpenClass"])
                    self.assertTrue(sheet_open)
                    self.assertEqual(after_pick["viewBox"], custom_vb)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_compact_mobile_header_at_360x640(self):
        context, page, console_errors, page_errors = self._open_map(360, 640)
        try:
            m = page.evaluate(
                """() => {
                    const hdr = document.querySelector('.amap header');
                    const stage = document.getElementById('stage');
                    const hdrScroll = document.getElementById('hdrScroll');
                    return {
                        hdrHeight: hdr.getBoundingClientRect().height,
                        stageHeight: stage.getBoundingClientRect().height,
                        docScrollW: document.documentElement.scrollWidth,
                        hdrScrollW: hdr.scrollWidth,
                        stripCanScrollX: hdrScroll.scrollWidth > hdrScroll.clientWidth,
                    };
                }"""
            )
            self.assertLessEqual(m["hdrHeight"], 104.0, f"Header too tall at 360x640: {m}")
            self.assertGreaterEqual(m["stageHeight"], 520.0, f"Stage too short at 360x640: {m}")
            self.assertLessEqual(m["docScrollW"], 360.5, f"Page horizontal overflow at 360x640: {m}")
            self.assertLessEqual(m["hdrScrollW"], 360.5, f"Header horizontal overflow at 360x640: {m}")
            self.assertTrue(m["stripCanScrollX"], f"Expected Row 2 control strip to scroll horizontally: {m}")
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_desktop_1280x800_keeps_persistent_sidebar_and_hides_toggle(self):
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            m = page.evaluate(
                """() => {
                    const btn = document.getElementById('bTray');
                    const closeBtn = document.getElementById('bTrayClose');
                    const aside = document.getElementById('aside');
                    const stage = document.getElementById('stage');
                    const asideRect = aside.getBoundingClientRect();
                    const stageRect = stage.getBoundingClientRect();
                    return {
                        btnDisplay: getComputedStyle(btn).display,
                        closeDisplay: getComputedStyle(closeBtn).display,
                        asideDisplay: getComputedStyle(aside).display,
                        asidePosition: getComputedStyle(aside).position,
                        asideWidth: asideRect.width,
                        asideLeft: asideRect.left,
                        stageRight: stageRect.right,
                    };
                }"""
            )
            self.assertEqual(m["btnDisplay"], "none")
            self.assertEqual(m["closeDisplay"], "none")
            self.assertEqual(m["asideDisplay"], "flex")
            self.assertEqual(m["asidePosition"], "static")
            self.assertAlmostEqual(m["asideWidth"], 320.0, delta=1.0)
            self.assertAlmostEqual(m["stageRight"], m["asideLeft"], delta=1.0)
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
