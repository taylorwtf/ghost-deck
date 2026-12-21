#!/usr/bin/env python3
"""Playwright regression tests for WCAG 2.2 AA contrast ratios and ARIA semantics across Ghost Deck and AMap."""

import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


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


def _clamp8(x):
    return max(0, min(255, int(round(x))))


def _apply_night_filter(rgb):
    """Apply CSS filter: sepia(0.85) hue-rotate(-35deg) saturate(2.2) brightness(0.9)."""
    r, g, b = rgb
    # sepia(0.85)
    a = 0.85
    r, g, b = (
        _clamp8((0.393 + 0.607 * (1 - a)) * r + (0.769 - 0.769 * (1 - a)) * g + (0.189 - 0.189 * (1 - a)) * b),
        _clamp8((0.349 - 0.349 * (1 - a)) * r + (0.686 + 0.314 * (1 - a)) * g + (0.168 - 0.168 * (1 - a)) * b),
        _clamp8((0.272 - 0.272 * (1 - a)) * r + (0.534 - 0.534 * (1 - a)) * g + (0.131 + 0.869 * (1 - a)) * b),
    )
    # hue-rotate(-35deg)
    rad = math.radians(-35.0)
    c, s = math.cos(rad), math.sin(rad)
    r, g, b = (
        _clamp8((0.213 + c * 0.787 - s * 0.213) * r + (0.715 - c * 0.715 - s * 0.715) * g + (0.072 - c * 0.072 + s * 0.928) * b),
        _clamp8((0.213 - c * 0.213 + s * 0.143) * r + (0.715 + c * 0.285 + s * 0.140) * g + (0.072 - c * 0.072 - s * 0.283) * b),
        _clamp8((0.213 - c * 0.213 - s * 0.787) * r + (0.715 - c * 0.715 + s * 0.715) * g + (0.072 + c * 0.928 + s * 0.072) * b),
    )
    # saturate(2.2)
    sat = 2.2
    r, g, b = (
        _clamp8((0.213 + 0.787 * sat) * r + (0.715 - 0.715 * sat) * g + (0.072 - 0.072 * sat) * b),
        _clamp8((0.213 - 0.213 * sat) * r + (0.715 + 0.285 * sat) * g + (0.072 - 0.072 * sat) * b),
        _clamp8((0.213 - 0.213 * sat) * r + (0.715 - 0.715 * sat) * g + (0.072 + 0.928 * sat) * b),
    )
    # brightness(0.9)
    return (_clamp8(r * 0.9), _clamp8(g * 0.9), _clamp8(b * 0.9))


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

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        raw = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestWcagStaticGuards(unittest.TestCase):
    def test_alr_acked_no_opacity_drop_and_night_overrides_present(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn(".alr-acked{opacity:.45}", html)
        self.assertIn("body.night .eb-tag", html)
        self.assertIn("body.night .fp-badge", html)
        self.assertIn("body.night .sev-HIGHchip", html)
        self.assertIn("body.night .btn.op-go", html)
        self.assertIn("body.night .btn.warn:hover", html)
        self.assertIn("body.night .op-mini.hot:hover", html)

    def test_amap_and_map_shell_static_tokens(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn(".amap .item:hover .sub{color:#8fa2b4}", js)
        self.assertIn(".amap .swatch.dk{color:#f8fafc}", js)
        self.assertIn("color:#f0716c", js)
        self.assertIn('role="status" aria-live="polite"', js)

        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as fh:
            map_html = fh.read()
        self.assertIn('for="deckAuthInput"', map_html)
        self.assertIn('id="deckAuthErr" role="alert"', map_html)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestWcagContrastAndAriaBrowser(unittest.TestCase):
    DECK_CANVAS_IDS = (
        "hudScopeC",
        "tlc",
        "opCanvas",
        "spk",
        "heatC",
        "phyBig",
        "lteC",
        "wf",
        "heat",
        "field",
        "graphC",
        "sigC",
        "dwC",
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_wcag_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write("TEST_HA_TOKEN\n")

        cls._orig_token_file = deck_server.HA_TOKEN_FILE
        cls._orig_ha_url = deck_server.HA_URL
        cls._orig_auth_token = deck_server.AUTH_TOKEN
        cls._orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "wcag-aa-test-token-0123456789"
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
        if getattr(cls, "deck_srv", None) is not None:
            cls.deck_srv.shutdown()
            cls.deck_srv.server_close()
        if getattr(cls, "mock_ha", None) is not None:
            cls.mock_ha.shutdown()
            cls.mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = cls._orig_token_file
        deck_server.HA_URL = cls._orig_ha_url
        deck_server.AUTH_TOKEN = cls._orig_auth_token
        if cls._orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls._orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_deck(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(f"{self.base_url}/?deck_token={self.deck_token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
            }"""
        )
        page.wait_for_timeout(120)
        return context, page, page_errors

    def _open_map(self, authenticated=True):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        if authenticated:
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
            page.wait_for_selector("#tray")
        else:
            page.goto(f"{self.base_url}/map/", wait_until="domcontentloaded")
            page.wait_for_function("() => typeof window.showDeckAuthPrompt === 'function'")
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay")
        return context, page, page_errors

    def test_deck_alr_acked_and_night_mode_contrast(self):
        context, page, page_errors = self._open_deck()
        try:
            # 1. Verify .alr-acked has opacity 1 and >= 4.5:1 contrast on #080c17 for body, .alr-state, .alr-act
            acked_styles = page.evaluate(
                """() => {
                    var box = document.getElementById('alrBox');
                    var row = document.createElement('div');
                    row.className = 'alr sev-HIGH alr-acked';
                    row.innerHTML = '<div class="at">1m</div><div class="ar">RULE_X<span class="alr-state">ACK</span></div><div class="dim">payload body</div><span class="alr-act">ACK</span>';
                    box.appendChild(row);
                    var csRow = getComputedStyle(row);
                    var csBody = getComputedStyle(row.querySelector('.dim'));
                    var csState = getComputedStyle(row.querySelector('.alr-state'));
                    var csAct = getComputedStyle(row.querySelector('.alr-act'));
                    var out = {
                        opacity: csRow.opacity,
                        rowColor: csRow.color,
                        bodyColor: csBody.color,
                        stateColor: csState.color,
                        actColor: csAct.color
                    };
                    box.removeChild(row);
                    return out;
                }"""
            )
            self.assertEqual(acked_styles["opacity"], "1")
            bg_well = (8, 12, 23)  # #080c17
            for key in ("rowColor", "bodyColor", "stateColor", "actColor"):
                ratio = _contrast_ratio(_parse_rgb(acked_styles[key]), bg_well)
                self.assertGreaterEqual(ratio, 4.5, f".alr-acked {key} failed 4.5:1 on #080c17: {ratio:.2f}")

            # 2. Verify body.night hot badges & CTAs stay >= 4.5:1 AFTER night filter applies
            page.click("#nightBtn")
            page.wait_for_timeout(80)
            night_pairs = page.evaluate(
                """() => {
                    var host = document.createElement('div');
                    host.style.position = 'fixed';
                    host.style.left = '20px';
                    host.style.top = '20px';
                    host.style.zIndex = '9999';
                    host.innerHTML =
                        '<span class="eb-tag" id="tEbTag">WARN</span>' +
                        '<span class="fp-badge" id="tFpBadge">PROBE</span>' +
                        '<span class="sevchip sev-HIGHchip" id="tSevHigh">HIGH</span>' +
                        '<button type="button" class="btn op-go" id="tOpGo">GO</button>' +
                        '<button type="button" class="btn warn" id="tBtnWarn">WARN</button>' +
                        '<span class="op-mini hot" id="tOpMini">GROK</span>';
                    document.getElementById('stage').appendChild(host);
                    function read(id) {
                        var cs = getComputedStyle(document.getElementById(id));
                        return { fg: cs.color, bg: cs.backgroundColor };
                    }
                    return {
                        ebTag: read('tEbTag'),
                        fpBadge: read('tFpBadge'),
                        sevHigh: read('tSevHigh'),
                        opGo: read('tOpGo')
                    };
                }"""
            )
            # Also hover .btn.warn and .op-mini.hot to test live :hover rules in body.night
            page.hover("#tBtnWarn")
            night_pairs["btnWarnHover"] = page.evaluate(
                "() => { var cs = getComputedStyle(document.getElementById('tBtnWarn')); return { fg: cs.color, bg: cs.backgroundColor }; }"
            )
            page.hover("#tOpMini")
            night_pairs["opMiniHover"] = page.evaluate(
                "() => { var cs = getComputedStyle(document.getElementById('tOpMini')); return { fg: cs.color, bg: cs.backgroundColor }; }"
            )

            for name, pair in night_pairs.items():
                fg_n = _apply_night_filter(_parse_rgb(pair["fg"]))
                bg_n = _apply_night_filter(_parse_rgb(pair["bg"]))
                ratio = _contrast_ratio(fg_n, bg_n)
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"body.night {name} failed 4.5:1 after filter: fg={pair['fg']}->{fg_n}, bg={pair['bg']}->{bg_n}, ratio={ratio:.2f}",
                )

            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_deck_landmarks_headings_canvases_and_toggles(self):
        context, page, page_errors = self._open_deck()
        try:
            # Landmarks and headings after #bootz dismissal
            structure = page.evaluate(
                """() => ({
                    headerCount: document.querySelectorAll('header#top').length,
                    navCount: document.querySelectorAll('nav#tabs').length,
                    mainCount: document.querySelectorAll('main#main').length,
                    h1Count: document.querySelectorAll('h1').length,
                    h1Text: document.querySelector('h1') ? document.querySelector('h1').textContent.trim() : '',
                    h2Count: document.querySelectorAll('h2').length,
                    divH2Count: document.querySelectorAll('div.h2').length
                })"""
            )
            self.assertEqual(structure["headerCount"], 1)
            self.assertEqual(structure["navCount"], 1)
            self.assertEqual(structure["mainCount"], 1)
            self.assertEqual(structure["h1Count"], 1)
            self.assertTrue(len(structure["h1Text"]) > 0)
            self.assertGreaterEqual(structure["h2Count"], 20)
            self.assertEqual(structure["divH2Count"], 0)

            # All 13 active canvases have role="img" and non-empty aria-label
            for cid in self.DECK_CANVAS_IDS:
                info = page.evaluate(
                    """(id) => {
                        var el = document.getElementById(id);
                        return el ? { role: el.getAttribute('role'), label: el.getAttribute('aria-label') } : null;
                    }""",
                    cid,
                )
                self.assertIsNotNone(info, f"Missing canvas #{cid}")
                self.assertEqual(info["role"], "img", f"Canvas #{cid} missing role='img'")
                self.assertTrue(bool(info["label"] and info["label"].strip()), f"Canvas #{cid} missing aria-label")

            # Toggle ARIA states: #findBtn, #opBtn, #sndBtn, #eyeBtn, #nightBtn
            self.assertEqual(page.get_attribute("#findBtn", "aria-expanded"), "false")
            page.click("#findBtn")
            self.assertEqual(page.get_attribute("#findBtn", "aria-expanded"), "true")
            page.click("#palX")
            self.assertEqual(page.get_attribute("#findBtn", "aria-expanded"), "false")

            self.assertEqual(page.get_attribute("#opBtn", "aria-expanded"), "false")
            page.click("#opBtn")
            self.assertEqual(page.get_attribute("#opBtn", "aria-expanded"), "true")
            page.click("#opDrwX")
            self.assertEqual(page.get_attribute("#opBtn", "aria-expanded"), "false")

            self.assertEqual(page.get_attribute("#sndBtn", "aria-pressed"), "true")
            page.click("#sndBtn")
            self.assertEqual(page.get_attribute("#sndBtn", "aria-pressed"), "false")
            page.click("#sndBtn")
            self.assertEqual(page.get_attribute("#sndBtn", "aria-pressed"), "true")

            self.assertEqual(page.get_attribute("#eyeBtn", "aria-pressed"), "false")
            page.click("#eyeBtn")
            self.assertEqual(page.get_attribute("#eyeBtn", "aria-pressed"), "true")

            self.assertEqual(page.get_attribute("#nightBtn", "aria-pressed"), "false")
            page.click("#nightBtn")
            self.assertEqual(page.get_attribute("#nightBtn", "aria-pressed"), "true")

            # #fbar .tb toggles
            page.click('.tab[data-v="field"]')
            fbar_states = page.evaluate(
                """() => Array.from(document.querySelectorAll('#fbar .tb')).map(el => ({
                    l: el.getAttribute('data-l'),
                    pressed: el.getAttribute('aria-pressed')
                }))"""
            )
            self.assertEqual(len(fbar_states), 4)
            for item in fbar_states:
                self.assertEqual(item["pressed"], "true")
            page.click('#fbar .tb[data-l="wifi"]')
            self.assertEqual(page.get_attribute('#fbar .tb[data-l="wifi"]', "aria-pressed"), "false")

            # #sceneRow .btn toggles
            page.click('.tab[data-v="act"]')
            page.click('#sceneRow .btn[data-s="hunt"]')
            scene_states = page.evaluate(
                """() => Array.from(document.querySelectorAll('#sceneRow .btn[data-s]')).reduce((acc, el) => {
                    acc[el.getAttribute('data-s')] = el.getAttribute('aria-pressed');
                    return acc;
                }, {})"""
            )
            self.assertEqual(scene_states, {"patrol": "false", "hunt": "true", "sleep": "false"})

            # #dwS watch toggle (mock /api/contact and /api/action)
            page.route(
                "**/api/contact*",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"key": "wifi:aa:bb:cc:dd:ee:ff", "kind": "wifi", "id": "TestAP", "watch": False, "note": "", "hist": []}),
                ),
            )
            page.route(
                "**/api/action",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"ok": True}),
                ),
            )
            page.evaluate("() => openDrawer('wifi:aa:bb:cc:dd:ee:ff')")
            page.wait_for_selector("#drawer", state="visible")
            self.assertEqual(page.get_attribute("#dwS", "aria-pressed"), "false")
            page.click("#dwS")
            page.wait_for_function("() => document.getElementById('dwS').getAttribute('aria-pressed') === 'true'")
            self.assertEqual(page.get_attribute("#dwS", "aria-pressed"), "true")

            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_amap_contrast_and_aria(self):
        context, page, page_errors = self._open_map(authenticated=True)
        try:
            # Headings, SVG floorplan, icon buttons, toast live region, dialog labels
            aria = page.evaluate(
                """() => {
                    const h1 = document.querySelector('.amap h1');
                    const svg = document.getElementById('svg');
                    const toast = document.getElementById('toast');
                    const iconBtns = ['bUndo', 'bGear', 'bHome'].map(id => {
                        const b = document.getElementById(id);
                        const ic = b ? b.querySelector('svg') : null;
                        return {
                            id,
                            label: b ? b.getAttribute('aria-label') : null,
                            svgHidden: ic ? ic.getAttribute('aria-hidden') : null
                        };
                    });
                    const dialogControls = ['tok', 'origin', 'bmode', 'fileIn', 'jsonIn'].map(id => {
                        const lbl = document.querySelector('label[for="' + id + '"]');
                        return {
                            id,
                            hasInput: Boolean(document.getElementById(id)),
                            hasLabel: Boolean(lbl && lbl.textContent.trim().length > 0)
                        };
                    });
                    return {
                        h1Text: h1 ? h1.textContent.trim() : '',
                        svgRole: svg ? svg.getAttribute('role') : null,
                        svgLabel: svg ? svg.getAttribute('aria-label') : null,
                        toastRole: toast ? toast.getAttribute('role') : null,
                        toastLive: toast ? toast.getAttribute('aria-live') : null,
                        iconBtns,
                        dialogControls
                    };
                }"""
            )
            self.assertTrue(len(aria["h1Text"]) > 0, "AMap missing active <h1>")
            self.assertEqual(aria["svgRole"], "img")
            self.assertTrue(bool(aria["svgLabel"] and aria["svgLabel"].strip()))
            self.assertEqual(aria["toastRole"], "status")
            self.assertEqual(aria["toastLive"], "polite")
            for btn in aria["iconBtns"]:
                self.assertTrue(bool(btn["label"] and btn["label"].strip()), f"Missing aria-label on #{btn['id']}")
                self.assertEqual(btn["svgHidden"], "true", f"Inner <svg> missing aria-hidden='true' on #{btn['id']}")
            for ctrl in aria["dialogControls"]:
                self.assertTrue(ctrl["hasInput"], f"Missing control #{ctrl['id']}")
                self.assertTrue(ctrl["hasLabel"], f"Missing associated <label for='{ctrl['id']}'>")

            # Toggle states on #bHermes and #bEdit
            self.assertEqual(page.get_attribute("#bHermes", "aria-pressed"), "false")
            page.evaluate("() => window.amap.core.voiceState(document.getElementById('bHermes'), 'listening', null)")
            self.assertEqual(page.get_attribute("#bHermes", "aria-pressed"), "true")
            page.evaluate("() => window.amap.core.voiceState(document.getElementById('bHermes'), 'idle', null)")
            self.assertEqual(page.get_attribute("#bHermes", "aria-pressed"), "false")

            self.assertEqual(page.get_attribute("#bEdit", "aria-pressed"), "false")
            page.click("#bEdit")
            self.assertEqual(page.get_attribute("#bEdit", "aria-pressed"), "true")
            page.click("#bDone")
            self.assertEqual(page.get_attribute("#bEdit", "aria-pressed"), "false")

            # Contrast: .item:hover .sub on #16202e
            page.wait_for_selector("#tray .item .sub")
            page.hover("#tray .item")
            sub_pair = page.evaluate(
                """() => {
                    const item = document.querySelector('#tray .item');
                    const sub = item.querySelector('.sub');
                    return {
                        fg: getComputedStyle(sub).color,
                        bg: getComputedStyle(item).backgroundColor
                    };
                }"""
            )
            sub_ratio = _contrast_ratio(_parse_rgb(sub_pair["fg"]), _parse_rgb(sub_pair["bg"]))
            self.assertGreaterEqual(sub_ratio, 4.5, f".item:hover .sub contrast too low: {sub_ratio:.2f}")

            # Contrast: Blue and Violet .swatch labels + .achip.stop
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show .swatch")
            # Start an animation so .achip.stop is rendered
            page.evaluate("() => window.amap.core.startAnim('light.living_room_lr1', 'aurora', true)")
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show .achip.stop")

            sheet_pairs = page.evaluate(
                """() => {
                    const out = {};
                    document.querySelectorAll('#sheet .swatch').forEach(el => {
                        const name = el.textContent.trim();
                        if (name === 'Blue' || name === 'Violet') {
                            const cs = getComputedStyle(el);
                            out[name] = { fg: cs.color, bg: cs.backgroundColor };
                        }
                    });
                    const stop = document.querySelector('#sheet .achip.stop');
                    if (stop) {
                        const cs = getComputedStyle(stop);
                        out.stop = { fg: cs.color, bg: cs.backgroundColor };
                    }
                    return out;
                }"""
            )
            self.assertIn("Blue", sheet_pairs)
            self.assertIn("Violet", sheet_pairs)
            self.assertIn("stop", sheet_pairs)
            for name in ("Blue", "Violet", "stop"):
                ratio = _contrast_ratio(_parse_rgb(sheet_pairs[name]["fg"]), _parse_rgb(sheet_pairs[name]["bg"]))
                self.assertGreaterEqual(ratio, 4.5, f"AMap {name} contrast too low: {ratio:.2f} ({sheet_pairs[name]})")

            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_map_auth_overlay_label_and_alert_role(self):
        context, page, page_errors = self._open_map(authenticated=False)
        try:
            info = page.evaluate(
                """() => {
                    const lbl = document.querySelector('label[for="deckAuthInput"]');
                    const err = document.getElementById('deckAuthErr');
                    return {
                        hasLabel: Boolean(lbl && lbl.textContent.trim().length > 0),
                        errRole: err ? err.getAttribute('role') : null
                    };
                }"""
            )
            self.assertTrue(info["hasLabel"], "#deckAuthInput missing associated <label>")
            self.assertEqual(info["errRole"], "alert", "#deckAuthErr missing role='alert'")
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
