"""Static Chrome 56 CSS guards and Playwright E2E tests for bottom Map/Tray view switcher."""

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


def _build_21_light_states():
    """Return 21 Home Assistant light entities (17 default + 4 extra)."""
    default_ids = [
        ("light.living_room_lr1", "Living 1", "on", 180),
        ("light.living_room_lr2", "Living 2", "off", 0),
        ("light.living_room_lr3", "Living 3", "on", 120),
        ("light.living_room_hue_lightstrip_plus_1", "Strip", "on", 200),
        ("light.kitchen_ki1", "Kitchen 1", "off", 0),
        ("light.kitchen_ki2", "Kitchen 2", "on", 160),
        ("light.kitchen_ki3", "Kitchen 3", "off", 0),
        ("light.kitchen_ki4", "Kitchen 4", "off", 0),
        ("light.office_office_1", "Office 1", "on", 220),
        ("light.office_office_2", "Office 2", "off", 0),
        ("light.office_office_3", "Office 3", "off", 0),
        ("light.office_office_4", "Office 4", "off", 0),
        ("light.bedroom_be1", "Bed 1", "off", 0),
        ("light.bedroom_be2", "Bed 2", "off", 0),
        ("light.bedroom_be3", "Bed 3", "off", 0),
        ("light.bedroom_be4", "Bed 4", "off", 0),
        ("light.hallway_hall", "Hall", "on", 90),
        ("light.bathroom_vanity", "Bath Vanity", "off", 0),
        ("light.closet_overhead", "Closet", "off", 0),
        ("light.patio_string", "Patio String", "on", 140),
        ("light.dining_pendant", "Dining Pendant", "off", 0),
    ]
    states = []
    for eid, name, st, bri in default_ids:
        attrs = {
            "friendly_name": name,
            "supported_color_modes": ["hs"],
        }
        if st == "on":
            attrs["brightness"] = bri
            attrs["hs_color"] = [35, 45]
        states.append({"entity_id": eid, "state": st, "attributes": attrs})
    return states


class _MockHA21Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            raw = json.dumps(_build_21_light_states()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 0:
            self.rfile.read(length)
        raw = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestBottomTabsStaticGuards(unittest.TestCase):
    def _read_amap(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected STYLE template literal in deck/amap_es56.js")
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
        return js, css

    def test_chrome56_bottom_tabs_and_compact_header_guards(self):
        js, css = self._read_amap()

        self.assertIn('id="bottomTabs"', js)
        self.assertIn('role="tablist"', js)
        self.assertIn('id="tabMap"', js)
        self.assertIn('id="tabTray"', js)

        m1100 = re.search(r"@media\s*\(max-width:1100px\)\{(.*?)\n\}", css, re.DOTALL)
        m600 = re.search(r"@media\s*\(max-width:600px\)\{(.*?)\n\}", css, re.DOTALL)
        self.assertIsNotNone(m1100, "Expected @media (max-width:1100px) block")
        self.assertIsNotNone(m600, "Expected @media (max-width:600px) block")

        block_1100 = m1100.group(1)
        block_600 = m600.group(1)

        self.assertIn(".amap .bottom-tabs{position:fixed;left:0;right:0;bottom:0;height:44px;display:flex;", block_1100)
        self.assertIn(".amap.view-tray #stage{display:none}", block_1100)

        for label, snippet in (("max-width:1100px", block_1100), ("max-width:600px", block_600)):
            self.assertIsNone(re.search(r"\binset\s*:", snippet), f"Chrome 56 guard: inset in {label}")
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", snippet), f"Chrome 56 guard: gap in {label}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", snippet), f"Chrome 56 guard: grid in {label}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", snippet), f"Chrome 56 guard: min/max/clamp in {label}")
            self.assertNotIn(":focus-visible", snippet, f"Chrome 56 guard: :focus-visible in {label}")


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestBottomTabsBrowser(unittest.TestCase):
    TARGET_VIEWPORTS = (
        (1024, 600),
        (960, 600),
        (600, 960),
        (360, 640),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_bottom_tabs_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_21\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-bottom-tabs"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHA21Handler)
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
        page.wait_for_function(
            "() => Boolean(window.amap && window.amap.core && window.amap.core.L && window.amap.core.L.lights.length >= 21)"
        )
        return context, page, console_errors, page_errors

    def test_bottom_switcher_exposes_all_21_tray_items_and_compact_header(self):
        tol = 0.5
        for width, height in self.TARGET_VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    # 1. Initial Map tab state
                    initial = page.evaluate(
                        """() => {
                            const hdr = document.querySelector('.amap header');
                            const stage = document.getElementById('stage');
                            const aside = document.getElementById('aside');
                            const nav = document.getElementById('bottomTabs');
                            const tabMap = document.getElementById('tabMap');
                            const tabTray = document.getElementById('tabTray');
                            const hdrR = hdr.getBoundingClientRect();
                            const navR = nav.getBoundingClientRect();
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                hdrScrollW: hdr.scrollWidth,
                                hdrH: hdrR.height,
                                stageDisplay: getComputedStyle(stage).display,
                                asideDisplay: getComputedStyle(aside).display,
                                navDisplay: getComputedStyle(nav).display,
                                navRole: nav.getAttribute('role'),
                                navH: navR.height,
                                navBottom: navR.bottom,
                                navWidth: navR.width,
                                mapSelected: tabMap.getAttribute('aria-selected'),
                                traySelected: tabTray.getAttribute('aria-selected'),
                            };
                        }"""
                    )
                    self.assertLessEqual(initial["docScrollW"], width + tol)
                    self.assertLessEqual(initial["hdrScrollW"], width + tol)
                    self.assertEqual(initial["stageDisplay"], "block")
                    self.assertEqual(initial["asideDisplay"], "none")
                    self.assertEqual(initial["navDisplay"], "flex")
                    self.assertEqual(initial["navRole"], "tablist")
                    self.assertAlmostEqual(initial["navH"], 44.0, delta=1.0)
                    self.assertAlmostEqual(initial["navBottom"], float(height), delta=1.0)
                    self.assertAlmostEqual(initial["navWidth"], float(width), delta=1.0)
                    self.assertEqual(initial["mapSelected"], "true")
                    self.assertEqual(initial["traySelected"], "false")

                    if width <= 600:
                        self.assertLessEqual(
                            initial["hdrH"],
                            104.0,
                            f".amap header exceeded 104px at {width}x{height}: {initial['hdrH']}",
                        )

                    # 2. Switch to Tray tab
                    page.click("#tabTray")
                    tray_state = page.evaluate(
                        """() => {
                            const stage = document.getElementById('stage');
                            const aside = document.getElementById('aside');
                            const nav = document.getElementById('bottomTabs');
                            const tabMap = document.getElementById('tabMap');
                            const tabTray = document.getElementById('tabTray');
                            const items = Array.from(document.querySelectorAll('#tray .item[data-light]'));
                            const asideR = aside.getBoundingClientRect();
                            const navR = nav.getBoundingClientRect();
                            const minRowH = items.reduce((m, el) => Math.min(m, el.getBoundingClientRect().height), Infinity);
                            return {
                                stageDisplay: getComputedStyle(stage).display,
                                asideDisplay: getComputedStyle(aside).display,
                                asideWidth: asideR.width,
                                asideBottom: asideR.bottom,
                                navTop: navR.top,
                                itemCount: items.length,
                                minRowH,
                                mapSelected: tabMap.getAttribute('aria-selected'),
                                traySelected: tabTray.getAttribute('aria-selected'),
                                docScrollW: document.documentElement.scrollWidth,
                            };
                        }"""
                    )
                    self.assertEqual(tray_state["stageDisplay"], "none")
                    self.assertEqual(tray_state["asideDisplay"], "flex")
                    self.assertAlmostEqual(tray_state["asideWidth"], float(width), delta=1.0)
                    self.assertLessEqual(tray_state["asideBottom"], tray_state["navTop"] + tol)
                    self.assertEqual(tray_state["itemCount"], 21)
                    self.assertGreaterEqual(tray_state["minRowH"], 44.0 - tol)
                    self.assertEqual(tray_state["mapSelected"], "false")
                    self.assertEqual(tray_state["traySelected"], "true")
                    self.assertLessEqual(tray_state["docScrollW"], width + tol)

                    # 3. Tapping a light item in Tray switches back to Map with fixture focused/selected
                    target_lid = "light.kitchen_ki2"
                    page.click(f'#tray .item[data-light="{target_lid}"]')
                    after_pick = page.evaluate(
                        """(lid) => {
                            const stage = document.getElementById('stage');
                            const aside = document.getElementById('aside');
                            const sheet = document.getElementById('sheet');
                            const lamp = document.querySelector('g.lamp[data-light="' + lid + '"]');
                            return {
                                stageDisplay: getComputedStyle(stage).display,
                                asideDisplay: getComputedStyle(aside).display,
                                mapSelected: document.getElementById('tabMap').getAttribute('aria-selected'),
                                sheetShown: sheet.classList.contains('show'),
                                sheetE: window.amap.core.sheetE,
                                lampSel: lamp ? lamp.classList.contains('sel') : false,
                            };
                        }""",
                        target_lid,
                    )
                    self.assertEqual(after_pick["stageDisplay"], "block")
                    self.assertEqual(after_pick["asideDisplay"], "none")
                    self.assertEqual(after_pick["mapSelected"], "true")
                    self.assertTrue(after_pick["sheetShown"])
                    self.assertEqual(after_pick["sheetE"], target_lid)
                    self.assertTrue(after_pick["lampSel"])

                    # Closing sheet returns focus to the fixture on the map
                    page.keyboard.press("Escape")
                    focused_light = page.evaluate(
                        "() => document.activeElement ? document.activeElement.getAttribute('data-light') : null"
                    )
                    self.assertEqual(focused_light, target_lid)

                    # 4. Keyboard ArrowRight / ArrowLeft on bottom tablist
                    page.focus("#tabMap")
                    page.keyboard.press("ArrowRight")
                    self.assertEqual(
                        page.evaluate("() => document.getElementById('tabTray').getAttribute('aria-selected')"),
                        "true",
                    )
                    page.keyboard.press("ArrowLeft")
                    self.assertEqual(
                        page.evaluate("() => document.getElementById('tabMap').getAttribute('aria-selected')"),
                        "true",
                    )

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_desktop_1280x800_hides_bottom_tabs_and_keeps_sidebar(self):
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            state = page.evaluate(
                """() => ({
                    navDisplay: getComputedStyle(document.getElementById('bottomTabs')).display,
                    stageDisplay: getComputedStyle(document.getElementById('stage')).display,
                    asideDisplay: getComputedStyle(document.getElementById('aside')).display,
                    itemCount: document.querySelectorAll('#tray .item[data-light]').length,
                })"""
            )
            self.assertEqual(state["navDisplay"], "none")
            self.assertEqual(state["stageDisplay"], "block")
            self.assertEqual(state["asideDisplay"], "flex")
            self.assertEqual(state["itemCount"], 21)
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_edit_mode_tap_to_place_from_tray_tab(self):
        for width, height in ((360, 640), (960, 600)):
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    page.click("#bEdit")
                    page.click("#tabTray")

                    target_lid = "light.living_room_lr1"
                    before = page.evaluate(
                        """(lid) => {
                            const core = window.amap.core;
                            const l = core.L.lights.find((x) => x.e === lid);
                            return {
                                x: l.x,
                                y: l.y,
                                stageDisplay: getComputedStyle(document.getElementById('stage')).display,
                                asideDisplay: getComputedStyle(document.getElementById('aside')).display,
                            };
                        }""",
                        target_lid,
                    )
                    self.assertEqual(before["stageDisplay"], "none")
                    self.assertEqual(before["asideDisplay"], "flex")

                    # Tap lamp item in Tray tab -> switches back to Map in tap-to-place mode
                    page.click(f'#tray .item[data-light="{target_lid}"]')
                    placing = page.evaluate(
                        """() => ({
                            stageDisplay: getComputedStyle(document.getElementById('stage')).display,
                            pending: window.amap.core._pendingPlaceLight,
                            hasPlacingCls: document.querySelector('.amap').classList.contains('placing'),
                            mapSelected: document.getElementById('tabMap').getAttribute('aria-selected'),
                        })"""
                    )
                    self.assertEqual(placing["stageDisplay"], "block")
                    self.assertEqual(placing["pending"], target_lid)
                    self.assertTrue(placing["hasPlacingCls"])
                    self.assertEqual(placing["mapSelected"], "true")

                    # Tap on SVG canvas -> places lamp at grid-snapped coordinates
                    svg_box = page.locator("#svg").bounding_box()
                    tap_x = svg_box["x"] + svg_box["width"] * 0.25
                    tap_y = svg_box["y"] + svg_box["height"] * 0.25
                    page.mouse.click(tap_x, tap_y)

                    after = page.evaluate(
                        """(lid) => {
                            const core = window.amap.core;
                            const l = core.L.lights.find((x) => x.e === lid);
                            return {
                                x: l.x,
                                y: l.y,
                                pending: core._pendingPlaceLight,
                                hasPlacingCls: document.querySelector('.amap').classList.contains('placing'),
                                undoLen: core.undoStack.length,
                                grid: core.grid(),
                            };
                        }""",
                        target_lid,
                    )
                    self.assertIsNone(after["pending"])
                    self.assertFalse(after["hasPlacingCls"])
                    self.assertEqual(after["undoLen"], 1)
                    self.assertEqual(after["x"] % after["grid"], 0)
                    self.assertEqual(after["y"] % after["grid"], 0)
                    self.assertNotEqual((after["x"], after["y"]), (before["x"], before["y"]))

                    # Escape cancels pending tap-to-place without exiting edit mode
                    page.click("#tabTray")
                    page.click(f'#tray .item[data-light="{target_lid}"]')
                    self.assertEqual(page.evaluate("() => window.amap.core._pendingPlaceLight"), target_lid)
                    page.keyboard.press("Escape")
                    after_esc = page.evaluate(
                        "() => ({ pending: window.amap.core._pendingPlaceLight, edit: window.amap.core.EDIT })"
                    )
                    self.assertIsNone(after_esc["pending"])
                    self.assertTrue(after_esc["edit"])

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
