"""Static and Playwright Chrome 56 CSS regression tests for AMap layout, backdrop, and dialog rules."""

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


def _strip_comments(css):
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _extract_amap_style():
    with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
        js = fh.read()
    m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
    if not m:
        raise AssertionError("Expected STYLE template literal in deck/amap_es56.js")
    css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
    return js, _strip_comments(css)


def _extract_map_html_styles():
    with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as fh:
        html = fh.read()
    blocks = re.findall(r"<style>(.*?)</style>", html, re.DOTALL)
    if not blocks:
        raise AssertionError("Expected <style> blocks in deck/map_es56.html")
    return html, _strip_comments("\n".join(blocks))


def _strip_supports_blocks(css, condition_fragment):
    """Remove @supports (...) { ... } blocks whose condition contains condition_fragment."""
    out = []
    i = 0
    n = len(css)
    needle = "@supports"
    while i < n:
        idx = css.find(needle, i)
        if idx < 0:
            out.append(css[i:])
            break
        out.append(css[i:idx])
        brace = css.find("{", idx)
        if brace < 0:
            out.append(css[idx:])
            break
        cond = css[idx:brace]
        depth = 0
        j = brace
        while j < n:
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        if condition_fragment not in cond:
            out.append(css[idx:j])
        i = j
    return "".join(out)


def _iter_simple_rules(css):
    """Yield (selector, body) pairs for non-nested CSS rules (skips @-rule headers)."""
    # Strip @media/@supports/@keyframes wrappers by descending into inner blocks for @media/@supports
    stripped = re.sub(r"@keyframes\s+[^{]+\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css, flags=re.DOTALL)
    for m in re.finditer(r"([^{}@;]+)\{([^{}]+)\}", stripped):
        sel = " ".join(m.group(1).split())
        body = m.group(2)
        if sel and not sel.startswith("@"):
            yield sel, body


def _rules_by_selector(css):
    """Return dict mapping normalized selector to concatenated rule bodies."""
    grouped = {}
    for sel, body in _iter_simple_rules(css):
        grouped.setdefault(sel, []).append(body)
    return {sel: ";".join(bodies) for sel, bodies in grouped.items()}


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if length:
            self.rfile.read(length)
        raw = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        states = [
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
        if self.path == "/api/states":
            raw = json.dumps(states).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path.startswith("/api/states/"):
            eid = self.path[len("/api/states/"):]
            for st in states:
                if st["entity_id"] == eid:
                    raw = json.dumps(st).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
        self.send_response(404)
        self.end_headers()


class TestAmapChrome56CssStatic(unittest.TestCase):
    def test_no_inset_and_explicit_trbl_edges(self):
        _, amap_css = _extract_amap_style()
        _, html_css = _extract_map_html_styles()

        for label, css in (("deck/amap_es56.js", amap_css), ("deck/map_es56.html", html_css)):
            self.assertIsNone(
                re.search(r"(?<![a-zA-Z-])inset\s*:", css),
                f"Unsupported CSS inset: found in {label}",
            )

        rules = _rules_by_selector(amap_css)
        for sel in (".amap", ".amap #stage::after", ".amap svg.map"):
            self.assertIn(sel, rules, f"Expected rule for {sel} in deck/amap_es56.js")
            body = rules[sel]
            for edge in ("top:0", "right:0", "bottom:0", "left:0"):
                self.assertIn(edge, body.replace(" ", ""), f"Missing {edge} on {sel}")

        html_rules = _rules_by_selector(html_css)
        self.assertIn("#amap-root", html_rules)
        for edge in ("top:0", "right:0", "bottom:0", "left:0"):
            self.assertIn(edge, html_rules["#amap-root"].replace(" ", ""), f"Missing {edge} on #amap-root")

    def test_no_css_math_functions_and_dialog_chrome56_width_bounds(self):
        _, amap_css = _extract_amap_style()
        _, html_css = _extract_map_html_styles()

        for label, css in (("deck/amap_es56.js", amap_css), ("deck/map_es56.html", html_css)):
            for pat, name in (
                (r"(?<![a-zA-Z-])min\s*\(", "min()"),
                (r"(?<![a-zA-Z-])max\s*\(", "max()"),
                (r"\bclamp\s*\(", "clamp()"),
            ):
                self.assertIsNone(
                    re.search(pat, css),
                    f"Unsupported CSS {name} found in {label}",
                )

        rules = _rules_by_selector(amap_css)
        self.assertIn(".amap dialog", rules)
        dialog_body = rules[".amap dialog"].replace(" ", "")
        self.assertIn("width:92vw", dialog_body)
        self.assertIn("max-width:520px", dialog_body)
        self.assertIn("min-width:280px", dialog_body)

    def test_no_transform_box_and_no_unanchored_ring_scale(self):
        _, amap_css = _extract_amap_style()
        _, html_css = _extract_map_html_styles()

        for label, css in (("deck/amap_es56.js", amap_css), ("deck/map_es56.html", html_css)):
            self.assertIsNone(
                re.search(r"transform-box\s*:", css),
                f"Unsupported CSS transform-box: found in {label}",
            )

        rules = _rules_by_selector(amap_css)
        self.assertIn(".amap g.lamp.press .ring", rules)
        self.assertNotIn("scale(", rules[".amap g.lamp.press .ring"])

    def test_backdrop_filter_guarded_with_supports_and_opaque_sheet_fallback(self):
        _, amap_css = _extract_amap_style()
        _, html_css = _extract_map_html_styles()

        unguarded_amap = _strip_supports_blocks(amap_css, "backdrop-filter")
        unguarded_html = _strip_supports_blocks(html_css, "backdrop-filter")

        for label, css in (("deck/amap_es56.js", unguarded_amap), ("deck/map_es56.html", unguarded_html)):
            self.assertIsNone(
                re.search(r"backdrop-filter\s*:", css),
                f"Unguarded backdrop-filter: found outside @supports in {label}",
            )

        self.assertRegex(
            amap_css,
            r"@supports\s*\(\s*backdrop-filter\s*:\s*blur\([^)]+\)\s*\)\s*\{[^}]*\.amap #sheet\{[^}]*backdrop-filter\s*:\s*blur\(14px\)",
        )

        unguarded_rules = _rules_by_selector(unguarded_amap)
        self.assertIn(".amap #sheet", unguarded_rules)
        bg_match = re.search(r"rgba\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*([0-9.]+)\s*\)", unguarded_rules[".amap #sheet"])
        self.assertIsNotNone(bg_match, "Expected rgba() fallback background on .amap #sheet")
        self.assertGreaterEqual(float(bg_match.group(1)), 0.94, "Expected high-opacity fallback on .amap #sheet")

    def test_achips_and_all_flex_gap_rules_have_chrome56_margin_fallbacks(self):
        _, amap_css = _extract_amap_style()
        html, html_css = _extract_map_html_styles()

        amap_rules = _rules_by_selector(amap_css)
        html_rules = _rules_by_selector(html_css)

        # .achips should use margin spacing directly and also be covered in map_es56.html
        self.assertIn(".amap .achips", amap_rules)
        self.assertIsNone(
            re.search(r"(?<![a-zA-Z-])gap\s*:", amap_rules[".amap .achips"]),
            ".amap .achips must not rely on flex gap in Chrome 56",
        )
        self.assertIn(".amap .achips>*", amap_rules)
        self.assertIn("margin:0 6px 6px 0", amap_rules[".amap .achips>*"])
        self.assertIn(".amap .achips>*", html_rules)
        self.assertIn("margin:0 6px 6px 0", html_rules[".amap .achips>*"])

        # Every remaining rule in amap_es56.js that still declares gap: must have a child margin override in map_es56.html
        for sel, body in _iter_simple_rules(amap_css):
            if re.search(r"(?<![a-zA-Z-])(?:row-|column-)?gap\s*:", body):
                has_fallback = any(
                    (hsel.startswith(sel + ">") or hsel.startswith(sel + " >")) and "margin" in hbody
                    for hsel, hbody in html_rules.items()
                )
                self.assertTrue(
                    has_fallback,
                    f"Flex gap rule '{sel}' in deck/amap_es56.js has no Chrome 56 margin override in deck/map_es56.html",
                )

        # Ensure existing ES56 polyfills remain intact
        for polyfill in ("String.prototype.padStart", "Array.prototype.flat", "Array.prototype.flatMap"):
            self.assertIn(polyfill, html)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapChrome56CssBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_c56_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-c56"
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
        page.wait_for_selector("svg.map g.lamp")
        return context, page, console_errors, page_errors

    def test_full_bleed_stage_achips_spacing_centered_ring_and_dialog_bounds(self):
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # 1. Full-bleed .amap and svg.map geometry
            geom = page.evaluate(
                """() => {
                    const amap = document.querySelector('.amap').getBoundingClientRect();
                    const stage = document.getElementById('stage').getBoundingClientRect();
                    const svg = document.querySelector('svg.map').getBoundingClientRect();
                    return { amap, stage, svg };
                }"""
            )
            self.assertEqual(round(geom["amap"]["width"]), 1280)
            self.assertEqual(round(geom["amap"]["height"]), 800)
            self.assertAlmostEqual(geom["svg"]["width"], geom["stage"]["width"], delta=1.5)
            self.assertAlmostEqual(geom["svg"]["height"], geom["stage"]["height"], delta=1.5)

            # 2. Lamp press ring stays centered without transform-box
            ring_check = page.evaluate(
                """() => {
                    const lamp = document.querySelector('g.lamp[data-light="light.living_room_lr1"]');
                    const ring = lamp.querySelector('.ring');
                    const before = ring.getBoundingClientRect();
                    lamp.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerId: 1, clientX: before.left + before.width / 2, clientY: before.top + before.height / 2 }));
                    const during = ring.getBoundingClientRect();
                    const rDuring = ring.getAttribute('r');
                    lamp.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 1, clientX: before.left + before.width / 2, clientY: before.top + before.height / 2 }));
                    const rAfter = ring.getAttribute('r');
                    return {
                        cxBefore: before.left + before.width / 2,
                        cyBefore: before.top + before.height / 2,
                        cxDuring: during.left + during.width / 2,
                        cyDuring: during.top + during.height / 2,
                        wBefore: before.width,
                        wDuring: during.width,
                        rDuring,
                        rAfter,
                    };
                }"""
            )
            self.assertAlmostEqual(ring_check["cxBefore"], ring_check["cxDuring"], delta=1.0)
            self.assertAlmostEqual(ring_check["cyBefore"], ring_check["cyDuring"], delta=1.0)
            self.assertGreater(ring_check["wDuring"], ring_check["wBefore"])
            self.assertEqual(ring_check["rDuring"], "15.3")
            self.assertEqual(ring_check["rAfter"], "13")

            # 3. Light sheet .achips margin spacing (no overlap, positive gap)
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show .achips .achip")
            achip_info = page.evaluate(
                """() => {
                    const chips = Array.from(document.querySelectorAll('#sheet .achips .achip'));
                    const first = chips[0].getBoundingClientRect();
                    const second = chips[1].getBoundingClientRect();
                    const cs = getComputedStyle(chips[0]);
                    return {
                        count: chips.length,
                        gapX: second.left - first.right,
                        marginRight: cs.marginRight,
                        marginBottom: cs.marginBottom,
                    };
                }"""
            )
            self.assertGreaterEqual(achip_info["count"], 2)
            self.assertEqual(achip_info["marginRight"], "6px")
            self.assertEqual(achip_info["marginBottom"], "6px")
            self.assertGreaterEqual(achip_info["gapX"], 5.0)

            # 4. Dialog bounds at 1280px (capped at 520px)
            page.evaluate("() => { const d = document.getElementById('dlgSettings'); d.showModal(); }")
            dlg_desktop = page.evaluate("() => document.getElementById('dlgSettings').getBoundingClientRect()")
            self.assertLessEqual(dlg_desktop["width"], 521.0)
            self.assertGreaterEqual(dlg_desktop["width"], 280.0)
            self.assertGreaterEqual(dlg_desktop["left"], 0.0)
            self.assertLessEqual(dlg_desktop["right"], 1280.0)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_dialog_bounded_on_narrow_320px_viewport(self):
        context, page, console_errors, page_errors = self._open_map(320, 568)
        try:
            page.evaluate("() => { const d = document.getElementById('dlgSettings'); d.showModal(); }")
            dlg = page.evaluate("() => document.getElementById('dlgSettings').getBoundingClientRect()")
            self.assertGreaterEqual(dlg["width"], 279.0)
            self.assertLessEqual(dlg["width"], 320.0 * 0.92 + 2.0)
            self.assertGreaterEqual(dlg["left"], 0.0)
            self.assertLessEqual(dlg["right"], 320.5)
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
