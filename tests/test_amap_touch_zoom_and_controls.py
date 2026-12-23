"""Regression tests for AMap two-finger pinch zoom, single-pointer controls, and keyboard shortcuts."""

import json
import os
import re
import shutil
import subprocess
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


class _MockHAStore:
    def __init__(self):
        self.calls = []
        self.states = [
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
                "state": "off",
                "attributes": {
                    "friendly_name": "Kitchen 1",
                    "supported_color_modes": ["brightness"],
                },
            },
        ]

    def make_handler(self):
        store = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send_json(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/states":
                    self._send_json(200, store.states)
                    return
                if self.path.startswith("/api/states/"):
                    eid = self.path[len("/api/states/"):]
                    for st in store.states:
                        if st["entity_id"] == eid:
                            self._send_json(200, st)
                            return
                self._send_json(404, {"message": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length).decode("utf-8") if length else "{}"
                try:
                    data = json.loads(body)
                except Exception:
                    data = {}
                store.calls.append((self.path, data))
                if self.path.startswith("/api/services/light/"):
                    svc = self.path.split("/")[-1]
                    eid = data.get("entity_id")
                    for st in store.states:
                        if st["entity_id"] == eid:
                            if svc == "turn_off":
                                st["state"] = "off"
                            elif svc == "turn_on":
                                st["state"] = "on"
                                if "brightness" in data:
                                    st["attributes"]["brightness"] = data["brightness"]
                    self._send_json(200, [])
                    return
                self._send_json(200, {})

        return Handler


class TestAmapStaticChrome56Guards(unittest.TestCase):
    def test_node_syntax_check_and_chrome56_js_and_css(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

        # Strip comments and string/template literals to verify no Chrome-56-incompatible JS operators
        code_only = []
        i = 0
        n = len(src)
        while i < n:
            ch = src[i]
            nxt = src[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                i += 2
                while i < n and src[i] != "\n":
                    i += 1
            elif ch == "/" and nxt == "*":
                i += 2
                while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                    i += 1
                i += 2
            elif ch in ("'", '"', "`"):
                quote = ch
                i += 1
                while i < n:
                    if src[i] == "\\":
                        i += 2
                        continue
                    if src[i] == quote:
                        i += 1
                        break
                    i += 1
            else:
                code_only.append(ch)
                i += 1
        scanned = "".join(code_only)
        self.assertIsNone(re.search(r"\?\.", scanned), "Optional chaining (?.) is unsupported in Chrome 56")
        self.assertIsNone(re.search(r"\?\?", scanned), "Nullish coalescing (??) is unsupported in Chrome 56")

        m = re.search(r"const STYLE = `(.*?)`;", src, re.DOTALL)
        self.assertIsNotNone(m)
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
        self.assertNotIn(":focus-visible", css)

        for sel in (
            r"\.amap \.pan-pad\{[^}]*\}",
            r"\.amap \.pan-row\{[^}]*\}",
            r"\.amap \.nudge-pad\{[^}]*\}",
            r"\.amap \.nudge-row\{[^}]*\}",
        ):
            match = re.search(sel, css, re.DOTALL)
            self.assertIsNotNone(match, f"Expected CSS rule {sel}")
            rule = match.group(0)
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", rule), f"Chrome 56 forbids gap in {rule}")
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])inset\s*:", rule), f"Chrome 56 forbids inset in {rule}")
            self.assertNotIn("min(", rule)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapTouchZoomAndControlsBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_touch_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_TOUCH\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-touch"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha_store = _MockHAStore()
        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), cls.mock_ha_store.make_handler())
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

    def _open_map(self, width=1280, height=800):
        self.mock_ha_store.calls.clear()
        context = self.browser.new_context(viewport={"width": width, "height": height}, has_touch=True)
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
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amap.core.svg)")
        page.wait_for_function("() => Boolean(window.amap.core.statesLoaded)")
        return context, page, console_errors, page_errors

    def test_two_finger_pinch_zoom_anchors_clamps_and_resets_cleanly(self):
        context, page, console_errors, page_errors = self._open_map(960, 600)
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const svg = core.svg;
                    const rect = svg.getBoundingClientRect();
                    const mx = rect.left + rect.width * 0.6;
                    const my = rect.top + rect.height * 0.45;

                    const dispatch = (target, type, id, x, y) => {
                        target.dispatchEvent(new PointerEvent(type, {
                            bubbles: true,
                            cancelable: true,
                            pointerId: id,
                            pointerType: 'touch',
                            clientX: x,
                            clientY: y,
                            isPrimary: id === 1,
                        }));
                    };

                    const beforeWorld = core.toWorld({ clientX: mx, clientY: my });
                    const startW = core.VB.w;

                    // Start first finger on a lamp to ensure pinch cancels tap/hold
                    const lamp = svg.querySelector('g[data-light="light.living_room_lr1"]');
                    dispatch(lamp || svg, 'pointerdown', 1, mx - 50, my);
                    dispatch(svg, 'pointerdown', 2, mx + 50, my);

                    // Spread fingers from 100px apart to 200px apart -> zoom in by 0.5x
                    dispatch(svg, 'pointermove', 1, mx - 100, my);
                    dispatch(svg, 'pointermove', 2, mx + 100, my);
                    const afterInWorld = core.toWorld({ clientX: mx, clientY: my });
                    const afterInVB = Object.assign({}, core.VB);

                    // Spread extremely wide to test lower clamp (320)
                    dispatch(svg, 'pointermove', 1, mx - 1000, my);
                    dispatch(svg, 'pointermove', 2, mx + 1000, my);
                    const clampedMinW = core.VB.w;

                    // Pinch extremely tight to test upper clamp (3200) and zero-distance guard
                    dispatch(svg, 'pointermove', 1, mx - 2, my);
                    dispatch(svg, 'pointermove', 2, mx + 2, my);
                    const clampedMaxW = core.VB.w;

                    // Zero-distance guard
                    dispatch(svg, 'pointermove', 1, mx, my);
                    dispatch(svg, 'pointermove', 2, mx, my);
                    const afterZeroVB = Object.assign({}, core.VB);

                    // Release both fingers
                    dispatch(svg, 'pointerup', 2, mx, my);
                    dispatch(svg, 'pointerup', 1, mx, my);

                    // Guard zoomAt against invalid inputs
                    const beforeBad = Object.assign({}, core.VB);
                    core.zoomAt(NaN, { x: 100, y: 100 });
                    core.zoomAt(0, { x: 100, y: 100 });
                    core.zoomAt(-1, { x: 100, y: 100 });
                    const afterBad = Object.assign({}, core.VB);

                    const sheetOpen = document.getElementById('sheet').classList.contains('show');
                    return {
                        startW,
                        afterInVB,
                        anchorDx: Math.abs(afterInWorld.x - beforeWorld.x),
                        anchorDy: Math.abs(afterInWorld.y - beforeWorld.y),
                        clampedMinW,
                        clampedMaxW,
                        afterZeroVB,
                        beforeBad,
                        afterBad,
                        sheetOpen,
                    };
                }"""
            )
            self.assertLess(res["afterInVB"]["w"], res["startW"])
            self.assertAlmostEqual(res["afterInVB"]["w"], res["startW"] * 0.5, delta=5.0)
            self.assertLess(res["anchorDx"], 1.0, f"Pinch anchor x drifted: {res}")
            self.assertLess(res["anchorDy"], 1.0, f"Pinch anchor y drifted: {res}")
            self.assertEqual(res["clampedMinW"], 320)
            self.assertEqual(res["clampedMaxW"], 3200)
            self.assertFalse(any(str(v) == "nan" for v in res["afterZeroVB"].values()))
            self.assertEqual(res["afterBad"], res["beforeBad"])
            self.assertFalse(res["sheetOpen"], "Releasing pinch must not open sheet")
            self.assertEqual(self.mock_ha_store.calls, [], "Releasing pinch over lamp must not toggle lamp")
            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_header_zoom_and_stage_pan_controls_sizing_behavior_and_sheet_hiding(self):
        context, page, console_errors, page_errors = self._open_map(960, 600)
        try:
            controls = page.evaluate(
                """() => {
                    const ids = ['bZoomOut', 'bZoomIn', 'bHome', 'bPanUp', 'bPanDown', 'bPanLeft', 'bPanRight'];
                    return ids.map((id) => {
                        const el = document.getElementById(id);
                        const r = el.getBoundingClientRect();
                        return {
                            id,
                            w: r.width,
                            h: r.height,
                            ariaLabel: el.getAttribute('aria-label'),
                            title: el.getAttribute('title'),
                        };
                    });
                }"""
            )
            for c in controls:
                self.assertGreaterEqual(c["w"], 43.5, f"Control {c['id']} width < 44px: {c}")
                self.assertGreaterEqual(c["h"], 43.5, f"Control {c['id']} height < 44px: {c}")
                self.assertTrue(c["ariaLabel"], f"Control {c['id']} missing aria-label")
                self.assertTrue(c["title"], f"Control {c['id']} missing title")

            # Zoom in, zoom out, reset
            w0 = page.evaluate("() => window.amap.core.VB.w")
            page.click("#bZoomIn")
            w_in = page.evaluate("() => window.amap.core.VB.w")
            self.assertLess(w_in, w0)

            page.click("#bZoomOut")
            w_out = page.evaluate("() => window.amap.core.VB.w")
            self.assertAlmostEqual(w_out, w0, delta=0.5)

            page.click("#bZoomIn")
            page.click("#bHome")
            vb_home = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            vb_base = page.evaluate("() => Object.assign({}, window.amap.core.BASE)")
            self.assertEqual(vb_home, vb_base)

            # Pan pad directions
            x0, y0 = vb_home["x"], vb_home["y"]
            page.click("#bPanUp")
            y_up = page.evaluate("() => window.amap.core.VB.y")
            self.assertLess(y_up, y0)

            page.click("#bPanDown")
            y_dn = page.evaluate("() => window.amap.core.VB.y")
            self.assertAlmostEqual(y_dn, y0, delta=0.5)

            page.click("#bPanLeft")
            x_lt = page.evaluate("() => window.amap.core.VB.x")
            self.assertLess(x_lt, x0)

            page.click("#bPanRight")
            x_rt = page.evaluate("() => window.amap.core.VB.x")
            self.assertAlmostEqual(x_rt, x0, delta=0.5)

            # Pan pad hides when #sheet.show is open and returns when closed
            self.assertNotEqual(page.evaluate("() => getComputedStyle(document.getElementById('panPad')).display"), "none")
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('panPad')).display"), "none")
            page.evaluate("() => window.amap.core.closeSheet()")
            self.assertNotEqual(page.evaluate("() => getComputedStyle(document.getElementById('panPad')).display"), "none")

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_keyboard_shortcuts_work_and_do_not_hijack_inputs(self):
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            w0 = page.evaluate("() => window.amap.core.VB.w")
            page.keyboard.press("=")
            w1 = page.evaluate("() => window.amap.core.VB.w")
            self.assertLess(w1, w0)

            page.keyboard.press("+")
            w2 = page.evaluate("() => window.amap.core.VB.w")
            self.assertLess(w2, w1)

            page.keyboard.press("-")
            w3 = page.evaluate("() => window.amap.core.VB.w")
            self.assertGreater(w3, w2)

            page.keyboard.press("0")
            self.assertEqual(
                page.evaluate("() => Object.assign({}, window.amap.core.VB)"),
                page.evaluate("() => Object.assign({}, window.amap.core.BASE)"),
            )

            # Arrow keys pan the map in live mode
            vb0 = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            page.keyboard.press("ArrowRight")
            self.assertGreater(page.evaluate("() => window.amap.core.VB.x"), vb0["x"])
            page.keyboard.press("ArrowLeft")
            self.assertAlmostEqual(page.evaluate("() => window.amap.core.VB.x"), vb0["x"], delta=0.5)
            page.keyboard.press("ArrowDown")
            self.assertGreater(page.evaluate("() => window.amap.core.VB.y"), vb0["y"])
            page.keyboard.press("ArrowUp")
            self.assertAlmostEqual(page.evaluate("() => window.amap.core.VB.y"), vb0["y"], delta=0.5)

            # Enter edit mode and focus a room name input: keys must NOT pan/zoom map
            page.click("#bEdit")
            page.wait_for_selector(".amap .item input")
            inp = page.locator(".amap .item input").first
            inp.focus()
            vb_before_input = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            page.keyboard.press("=")
            page.keyboard.press("-")
            page.keyboard.press("0")
            page.keyboard.press("ArrowRight")
            vb_after_input = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            self.assertEqual(vb_after_input, vb_before_input, "Shortcuts must not hijack focused inputs")

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_single_pointer_tap_hold_and_pan_preserved(self):
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # 1. Single-pointer tap on lamp toggles it
            page.evaluate(
                """() => {
                    const lamp = document.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                    lamp.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 10, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                    lamp.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 10, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                }"""
            )
            page.wait_for_timeout(150)
            self.assertTrue(
                any(path == "/api/services/light/turn_off" and data.get("entity_id") == "light.living_room_lr1"
                    for path, data in self.mock_ha_store.calls),
                f"Expected turn_off call on lamp tap, got: {self.mock_ha_store.calls}",
            )

            # 2. Single-pointer 480ms hold on lamp opens sheet
            page.evaluate(
                """() => {
                    const lamp = document.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                    lamp.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 11, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                }"""
            )
            page.wait_for_selector("#sheet.show", timeout=1500)
            page.evaluate(
                """() => {
                    const svg = window.amap.core.svg;
                    svg.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 11, pointerType: 'touch', clientX: 0, clientY: 0
                    }));
                }"""
            )

            # Single-tap preset button (50%) in sheet works
            self.mock_ha_store.calls.clear()
            page.click("#sheet button[data-act='50']")
            page.wait_for_timeout(150)
            self.assertTrue(
                any(path == "/api/services/light/turn_on" and data.get("entity_id") == "light.living_room_lr1"
                    for path, data in self.mock_ha_store.calls),
                f"Expected turn_on call from 50% preset, got: {self.mock_ha_store.calls}",
            )
            page.click("#sheet button[data-act='close']")
            self.assertFalse(page.evaluate("() => document.getElementById('sheet').classList.contains('show')"))

            # 3. Single-pointer drag on background pans
            x0 = page.evaluate("() => window.amap.core.VB.x")
            page.evaluate(
                """() => {
                    const svg = window.amap.core.svg;
                    const r = svg.getBoundingClientRect();
                    const x = r.left + 20, y = r.top + 20;
                    svg.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 12, pointerType: 'touch', clientX: x, clientY: y
                    }));
                    svg.dispatchEvent(new PointerEvent('pointermove', {
                        bubbles: true, cancelable: true, pointerId: 12, pointerType: 'touch', clientX: x + 60, clientY: y
                    }));
                    svg.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 12, pointerType: 'touch', clientX: x + 60, clientY: y
                    }));
                }"""
            )
            x1 = page.evaluate("() => window.amap.core.VB.x")
            self.assertLess(x1, x0)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_edit_mode_select_tap_to_move_nudge_and_undo(self):
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            page.click("#bEdit")
            page.wait_for_selector("#bNudgeUp")

            # Verify edit tray nudge buttons are 44x44px
            nudge_sizes = page.evaluate(
                """() => ['bNudgeUp', 'bNudgeDown', 'bNudgeLeft', 'bNudgeRight'].map((id) => {
                    const r = document.getElementById(id).getBoundingClientRect();
                    return { id, w: r.width, h: r.height };
                })"""
            )
            for s in nudge_sizes:
                self.assertGreaterEqual(s["w"], 43.5, f"{s['id']} width < 44px: {s}")
                self.assertGreaterEqual(s["h"], 43.5, f"{s['id']} height < 44px: {s}")

            # 1. Tap lamp in edit mode to select it
            orig_lamp = page.evaluate(
                "() => { const l = window.amap.core.L.lights.find((x) => x.e === 'light.living_room_lr1'); return { x: l.x, y: l.y }; }"
            )
            page.evaluate(
                """() => {
                    const lamp = document.querySelector('g[data-light="light.living_room_lr1"]');
                    const r = lamp.getBoundingClientRect();
                    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                    lamp.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 20, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                    lamp.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 20, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                }"""
            )
            self.assertEqual(page.evaluate("() => window.amap.core.selectedLamp"), "light.living_room_lr1")
            self.assertFalse(page.evaluate("() => document.getElementById('sheet').classList.contains('show')"))

            # Nudge lamp right via tray button (+grid) and down via ArrowDown (+grid)
            grid = page.evaluate("() => window.amap.core.grid()")
            page.click("#bNudgeRight")
            after_btn = page.evaluate(
                "() => { const l = window.amap.core.L.lights.find((x) => x.e === 'light.living_room_lr1'); return { x: l.x, y: l.y }; }"
            )
            self.assertEqual(after_btn["x"], orig_lamp["x"] + grid)
            self.assertEqual(after_btn["y"], orig_lamp["y"])

            page.keyboard.press("ArrowDown")
            after_key = page.evaluate(
                "() => { const l = window.amap.core.L.lights.find((x) => x.e === 'light.living_room_lr1'); return { x: l.x, y: l.y }; }"
            )
            self.assertEqual(after_key["x"], orig_lamp["x"] + grid)
            self.assertEqual(after_key["y"], orig_lamp["y"] + grid)

            # Tap map point to move selected lamp to snapped coordinate
            page.evaluate(
                """() => {
                    const svg = window.amap.core.svg;
                    const ctm = svg.getScreenCTM();
                    const pt = svg.createSVGPoint();
                    pt.x = 900;
                    pt.y = 550;
                    const sp = pt.matrixTransform(ctm);
                    const room = svg.querySelector('polygon.room[data-room="living_room"]');
                    room.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 21, pointerType: 'touch', clientX: sp.x, clientY: sp.y
                    }));
                    room.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 21, pointerType: 'touch', clientX: sp.x, clientY: sp.y
                    }));
                }"""
            )
            after_tap_move = page.evaluate(
                "() => { const l = window.amap.core.L.lights.find((x) => x.e === 'light.living_room_lr1'); return { x: l.x, y: l.y }; }"
            )
            self.assertEqual(after_tap_move, {"x": 900, "y": 550})

            # Undo restores previous position
            page.click("#bUndo")
            after_undo = page.evaluate(
                "() => { const l = window.amap.core.L.lights.find((x) => x.e === 'light.living_room_lr1'); return { x: l.x, y: l.y }; }"
            )
            self.assertEqual(after_undo, after_key)

            # 2. Tap a room corner (rect.vtx) to select and nudge it with undo
            page.evaluate(
                """() => {
                    const vtx = document.querySelector('rect.vtx[data-node="0,350"]');
                    const r = vtx.getBoundingClientRect();
                    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                    vtx.dispatchEvent(new PointerEvent('pointerdown', {
                        bubbles: true, cancelable: true, pointerId: 22, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                    vtx.dispatchEvent(new PointerEvent('pointerup', {
                        bubbles: true, cancelable: true, pointerId: 22, pointerType: 'touch', clientX: cx, clientY: cy
                    }));
                }"""
            )
            self.assertEqual(page.evaluate("() => window.amap.core.selectedNode"), "0,350")
            page.click("#bNudgeRight")
            self.assertEqual(page.evaluate("() => window.amap.core.selectedNode"), f"{grid},350")
            patio_pts = page.evaluate("() => window.amap.core.L.rooms.find((r) => r.id === 'patio').p")
            self.assertIn([grid, 350], patio_pts)

            # Undo restores corner
            page.click("#bUndo")
            patio_pts_undo = page.evaluate("() => window.amap.core.L.rooms.find((r) => r.id === 'patio').p")
            self.assertIn([0, 350], patio_pts_undo)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
