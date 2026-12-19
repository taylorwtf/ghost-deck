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


def _parse_rgb(color_str):
    m = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", color_str or "")
    if not m:
        raise ValueError(f"Unparseable RGB color: {color_str!r}")
    return tuple(int(x) for x in m.groups())


def _rel_lum(rgb):
    def chan(c):
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def _contrast_ratio(rgb1, rgb2):
    l1 = _rel_lum(rgb1)
    l2 = _rel_lum(rgb2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/status":
            raw = json.dumps({"state": "idle", "reply": ""}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 1",
                        "brightness": 180,
                        "supported_color_modes": ["hs"],
                        "hs_color": [35, 45],
                    },
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Kitchen 1",
                        "brightness": 200,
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


class TestMapTokenStaticGuards(unittest.TestCase):
    def test_map_shell_defines_shared_tokens_and_es5_safe_script(self):
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = f.read()

        self.assertIn("--ui-border-default:#627394", html)
        self.assertIn("--ui-border-hover:#8aa0c8", html)
        self.assertIn("--ui-border-active:#2dccd3", html)
        self.assertIn("color-scheme:dark", html)
        self.assertNotIn("border:1px solid #22293b", html.lower())
        self.assertNotIn("border:1px solid #323b52", html.lower())
        self.assertNotIn(":focus-visible", html)

    def test_amap_core_uses_tokens_and_keeps_structural_strokes(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(REPO_ROOT, "src", "amap", "theme.js"), "r", encoding="utf-8") as f:
            theme_js = f.read()

        for text in (theme_js, js):
            self.assertIn("var(--ui-border-default,#627394)", text)
            self.assertIn("var(--ui-border-hover,#8aa0c8)", text)
            self.assertIn("var(--ui-border-active,#2dccd3)", text)
            self.assertIn(".amap .item input{", text)
            self.assertIn(".amap button.solid:focus{box-shadow:0 0 0 2px #05070B}", text)
            self.assertNotIn(":focus-visible", text)
            self.assertNotIn("border:1px solid #2A3A4E", text)
        # Non-interactive structural dividers and SVG floorplan grid strokes stay on P.line / P.line2
        self.assertIn("background:${P.panel};border-bottom:1px solid ${P.line};z-index:6", theme_js)
        self.assertIn(".amap .grid path{stroke:${P.line2}", theme_js)
        self.assertIn("background:${P.panel};border-left:1px solid ${P.line};", theme_js)
        self.assertIn("border-top:1px solid ${P.line};", theme_js)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestMapBorderAndFocusTokensBrowser(unittest.TestCase):
    EXPECTED_DEFAULT_BORDER = (98, 115, 148)  # #627394
    EXPECTED_ACTIVE_OUTLINE = (45, 204, 211)  # #2DCCD3
    SURFACES = {
        "P.bg": (5, 7, 11),
        "P.panel": (13, 19, 28),
        "P.panel2": (22, 32, 46),
        "P.stage": (11, 18, 32),
        "auth_card": (8, 12, 23),
        "auth_input": (5, 8, 15),
    }

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_map_tokens_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_map_config_file = deck_server.MAP_CONFIG_FILE
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-border-focus"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        cls.map_config_file = os.path.join(cls.tmpdir, "map_config.json")
        with open(cls.map_config_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "voiceUrl": f"http://127.0.0.1:{cls.mock_ha.server_port}",
                    "layout": {
                        "meta": {"name": "Apartment", "grid": 25, "planRev": 1},
                        "rooms": [
                            {
                                "id": "living_room",
                                "name": "Living Room",
                                "p": [[50, 50], [450, 50], [450, 350], [50, 350]],
                            }
                        ],
                        "lights": [
                            {"e": "light.living_room_lr1", "x": 200, "y": 150, "name": "Living 1"},
                            {"e": "light.kitchen_ki1", "x": 320, "y": 200, "name": "Kitchen 1"},
                        ],
                        "furn": [],
                        "doors": [],
                        "scenes": [
                            {"id": "relax", "name": "Relax", "icon": "moon", "actions": []}
                        ],
                    },
                    "knownLights": [
                        ["light.living_room_lr1", "Living 1"],
                        ["light.kitchen_ki1", "Kitchen 1"],
                    ],
                },
                f,
            )

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"
        deck_server.MAP_CONFIG_FILE = cls.map_config_file

        cls.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.deck_thread = threading.Thread(target=cls.deck_srv.serve_forever, daemon=True)
        cls.deck_thread.start()

        cls.base_url = f"http://127.0.0.1:{cls.deck_srv.server_port}"

        cls.pw = sync_playwright().start()
        chrome_path = "/usr/bin/google-chrome"
        launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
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
        deck_server.MAP_CONFIG_FILE = cls.orig_map_config_file
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_map_page(self, authenticated=True):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        console_errors = []
        page_errors = []
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        if authenticated:
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
            page.wait_for_selector("#tray[tabindex='0']")
        else:
            page.goto(f"{self.base_url}/map/", wait_until="domcontentloaded")
            page.wait_for_function("() => typeof window.showDeckAuthPrompt === 'function'")
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay")
        return context, page, console_errors, page_errors

    def _assert_focus_ring(self, page, selector, surface_key, expect_c40_shadow=False, expect_border_active=False):
        info = page.evaluate(
            """(sel) => {
                const el = document.querySelector(sel);
                if (!el) return null;
                el.focus();
                const cs = getComputedStyle(el);
                return {
                    focused: document.activeElement === el,
                    outlineStyle: cs.outlineStyle,
                    outlineWidth: cs.outlineWidth,
                    outlineColor: cs.outlineColor,
                    outlineOffset: cs.outlineOffset,
                    borderTopColor: cs.borderTopColor,
                    boxShadow: cs.boxShadow,
                };
            }""",
            selector,
        )
        self.assertIsNotNone(info, f"Selector not found: {selector}")
        self.assertTrue(info["focused"], f"Element did not receive focus: {selector}")
        self.assertEqual(info["outlineStyle"], "solid", f"Expected solid outline on {selector}")
        self.assertEqual(info["outlineWidth"], "2px", f"Expected 2px outline on {selector}")
        outline_rgb = _parse_rgb(info["outlineColor"])
        self.assertEqual(outline_rgb, self.EXPECTED_ACTIVE_OUTLINE, f"Unexpected outline color on {selector}")
        ratio = _contrast_ratio(outline_rgb, self.SURFACES[surface_key])
        self.assertGreaterEqual(ratio, 8.0, f"Focus outline contrast too low on {selector}: {ratio:.2f}")
        if expect_border_active:
            self.assertEqual(_parse_rgb(info["borderTopColor"]), self.EXPECTED_ACTIVE_OUTLINE)
        if expect_c40_shadow:
            self.assertIn("rgb(5, 7, 11) 0px 0px 0px 2px", info["boxShadow"], f"Missing C40 shadow on {selector}: {info['boxShadow']}")

    def test_map_borders_focus_rings_and_structural_strokes(self):
        context, page, console_errors, page_errors = self._open_map_page(authenticated=True)
        try:
            # Verify :root tokens and color-scheme
            tokens = page.evaluate(
                """() => {
                    const cs = getComputedStyle(document.documentElement);
                    return {
                        def: cs.getPropertyValue('--ui-border-default').trim(),
                        hov: cs.getPropertyValue('--ui-border-hover').trim(),
                        act: cs.getPropertyValue('--ui-border-active').trim(),
                        scheme: cs.colorScheme,
                    };
                }"""
            )
            self.assertEqual(tokens["def"].lower(), "#627394")
            self.assertEqual(tokens["hov"].lower(), "#8aa0c8")
            self.assertEqual(tokens["act"].lower(), "#2dccd3")
            self.assertIn("dark", tokens["scheme"])

            # Verify interactive control borders resolve to #627394 (>= 3.44:1 contrast)
            for sel, surface in [
                ("#bHermes", "P.panel"),
                (".amap button.scene", "P.panel"),
                ("#bAllOff", "P.panel"),
                ("#bEdit", "P.panel"),
                ("#bHome", "P.panel"),
            ]:
                color = page.evaluate("(s) => getComputedStyle(document.querySelector(s)).borderTopColor", sel)
                rgb = _parse_rgb(color)
                self.assertEqual(rgb, self.EXPECTED_DEFAULT_BORDER, f"Unexpected border color on {sel}: {color}")
                self.assertGreaterEqual(_contrast_ratio(rgb, self.SURFACES[surface]), 3.0)

            # Verify focus rings across header buttons and #tray
            for sel, surface in [
                ("#bHermes", "P.panel"),
                (".amap button.scene", "P.panel"),
                ("#bAllOff", "P.panel"),
                ("#bEdit", "P.panel"),
                ("#bHome", "P.panel"),
                ("#tray", "P.panel"),
            ]:
                self._assert_focus_ring(page, sel, surface)

            # Verify #tray uses inset offset so it is not clipped by overflow:hidden
            tray_offset = page.evaluate("() => { const t = document.getElementById('tray'); t.focus(); return getComputedStyle(t).outlineOffset; }")
            self.assertEqual(tray_offset, "-2px")

            # Verify edit mode: room-edit inputs, SVG grid strokes, and solid #bDone button (C40 two-color ring)
            page.click("#bEdit")
            page.wait_for_selector(".amap .item input")
            room_inp_color = page.evaluate("() => getComputedStyle(document.querySelector('.amap .item input')).borderTopColor")
            self.assertEqual(_parse_rgb(room_inp_color), self.EXPECTED_DEFAULT_BORDER)
            grid_stroke = page.evaluate("() => { const p = document.querySelector('.amap .grid path'); return p ? getComputedStyle(p).stroke : null; }")
            if grid_stroke is not None:
                self.assertEqual(_parse_rgb(grid_stroke), (51, 70, 92))  # P.line2 #33465C
            self._assert_focus_ring(page, ".amap .item input", "P.panel", expect_border_active=True)
            self._assert_focus_ring(page, "#bDone", "P.panel", expect_c40_shadow=True)
            page.click("#bDone")

            # Verify sheet controls (.bar, .swatch, .achip) via opening a lamp sheet
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show .bar")
            for sel in (".amap .bar", ".amap .swatch"):
                c = page.evaluate("(s) => getComputedStyle(document.querySelector(s)).borderTopColor", sel)
                self.assertEqual(_parse_rgb(c), self.EXPECTED_DEFAULT_BORDER, f"Unexpected border on {sel}")
            if page.locator(".amap .achip").count() > 0:
                c = page.evaluate("() => getComputedStyle(document.querySelector('.amap .achip')).borderTopColor")
                self.assertEqual(_parse_rgb(c), self.EXPECTED_DEFAULT_BORDER, "Unexpected border on .amap .achip")

            # Verify #dlgSettings dialog border, form controls, and solid Save button
            page.evaluate("() => { const d = document.getElementById('dlgSettings'); if (d.showModal) d.showModal(); else d.setAttribute('open', ''); if (document.activeElement) document.activeElement.blur(); }")
            page.wait_for_selector("#dlgSettings[open]")
            for sel in ("#dlgSettings", "#tok", "#origin", "#bmode"):
                c = page.evaluate("(s) => getComputedStyle(document.querySelector(s)).borderTopColor", sel)
                self.assertEqual(_parse_rgb(c), self.EXPECTED_DEFAULT_BORDER, f"Unexpected border on {sel}")
            for sel in ("#tok", "#origin", "#bmode"):
                self._assert_focus_ring(page, sel, "P.panel", expect_border_active=True)
            self._assert_focus_ring(page, "#saveSettings", "P.panel", expect_c40_shadow=True)

            # Verify non-interactive structural dividers stayed on P.line
            structural = page.evaluate(
                """() => ({
                    header: getComputedStyle(document.querySelector('.amap header')).borderBottomColor,
                    aside: getComputedStyle(document.querySelector('.amap aside')).borderLeftColor,
                    hint: getComputedStyle(document.querySelector('.amap #hint')).borderTopColor,
                })"""
            )
            self.assertEqual(_parse_rgb(structural["header"]), (36, 48, 61))  # P.line #24303D
            self.assertEqual(_parse_rgb(structural["aside"]), (36, 48, 61))
            self.assertEqual(_parse_rgb(structural["hint"]), (36, 48, 61))

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_auth_overlay_borders_and_focus_rings(self):
        context, page, console_errors, page_errors = self._open_map_page(authenticated=False)
        try:
            card_border = page.evaluate("() => getComputedStyle(document.querySelector('#deckAuthOverlay .deck-auth-card')).borderTopColor")
            self.assertEqual(_parse_rgb(card_border), self.EXPECTED_DEFAULT_BORDER)
            self.assertGreaterEqual(_contrast_ratio(_parse_rgb(card_border), self.SURFACES["auth_card"]), 3.0)

            # Blur input first to verify unfocused default border color
            inp_border = page.evaluate(
                """() => {
                    const inp = document.getElementById('deckAuthInput');
                    inp.blur();
                    return getComputedStyle(inp).borderTopColor;
                }"""
            )
            self.assertEqual(_parse_rgb(inp_border), self.EXPECTED_DEFAULT_BORDER)
            self.assertGreaterEqual(_contrast_ratio(_parse_rgb(inp_border), self.SURFACES["auth_input"]), 3.0)

            self._assert_focus_ring(page, "#deckAuthInput", "auth_card", expect_border_active=True)
            self._assert_focus_ring(page, "#deckAuthBtn", "auth_card", expect_c40_shadow=True)

            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
