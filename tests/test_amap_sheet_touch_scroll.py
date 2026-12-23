"""Static CSS guards and Playwright CDP touch tests for #sheet pan-y scrolling and bindBar gesture lock."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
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

FULL_LIGHT_ID = "light.living_room_lr1"
LIVING_LIGHTS = [
    ("light.living_room_lr1", "Living 1"),
    ("light.living_room_lr2", "Living 2"),
    ("light.living_room_lr3", "Living 3"),
    ("light.living_room_hue_lightstrip_plus_1", "Strip"),
]


class _MockHAServer:
    """In-process mock Home Assistant REST API recording light service calls."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset()

    def reset(self):
        with self.lock:
            self.service_calls = []
            self.states = {}
            for eid, name in LIVING_LIGHTS:
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "on",
                    "attributes": {
                        "friendly_name": name,
                        "brightness": 180,
                        "color_temp_kelvin": 3200,
                        "min_color_temp_kelvin": 2000,
                        "max_color_temp_kelvin": 6535,
                        "hs_color": [35, 60],
                        "supported_color_modes": ["color_temp", "hs"],
                    },
                }

    def clear_calls(self):
        with self.lock:
            self.service_calls.clear()

    def get_calls(self):
        with self.lock:
            return list(self.service_calls)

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
                    with store.lock:
                        payload = list(store.states.values())
                    self._send_json(200, payload)
                    return
                if self.path.startswith("/api/states/"):
                    eid = self.path[len("/api/states/"):]
                    with store.lock:
                        st = store.states.get(eid)
                    if st is None:
                        self._send_json(404, {"message": "Not found"})
                    else:
                        self._send_json(200, st)
                    return
                self._send_json(404, {"message": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                if self.path in ("/api/services/light/turn_on", "/api/services/light/turn_off"):
                    svc = self.path.rsplit("/", 1)[-1]
                    with store.lock:
                        store.service_calls.append({"service": svc, "path": self.path, "data": data})
                        eid = data.get("entity_id")
                        if eid in store.states:
                            st = store.states[eid]
                            if svc == "turn_off":
                                st["state"] = "off"
                                st["attributes"].pop("brightness", None)
                            else:
                                st["state"] = "on"
                                if "brightness" in data:
                                    st["attributes"]["brightness"] = data["brightness"]
                                if "kelvin" in data:
                                    st["attributes"]["color_temp_kelvin"] = data["kelvin"]
                                if "hs_color" in data:
                                    st["attributes"]["hs_color"] = data["hs_color"]
                    self._send_json(200, [])
                    return
                self._send_json(404, {"message": "Unknown service"})

        return Handler


class TestAmapSheetTouchScrollStatic(unittest.TestCase):
    def test_sheet_and_bar_css_allow_pan_y(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m)
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))

        sheet_rule = re.search(r"\.amap #sheet\{[^}]*\}", css, re.DOTALL)
        self.assertIsNotNone(sheet_rule)
        self.assertIn("overflow-y:auto", sheet_rule.group(0))
        self.assertIn("touch-action:pan-y", sheet_rule.group(0))

        bar_rule = re.search(r"\.amap \.bar\{[^}]*\}", css, re.DOTALL)
        self.assertIsNotNone(bar_rule)
        self.assertIn("touch-action:pan-y", bar_rule.group(0))
        self.assertNotIn("touch-action:none", bar_rule.group(0))

        # Ensure bindBar handles pointercancel and lostpointercapture
        self.assertIn('bar.addEventListener("pointercancel"', js)
        self.assertIn('bar.addEventListener("lostpointercapture"', js)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapSheetTouchScrollBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_touch_scroll_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_TOUCH\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-touch-scroll"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha_store = _MockHAServer()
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

    def _open_map_touch(self, width, height):
        self.mock_ha_store.reset()
        context = self.browser.new_context(
            viewport={"width": width, "height": height},
            has_touch=True,
            is_mobile=(width <= 500),
        )
        page = context.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_function(
            "() => window.amap.bridge && window.amap.bridge.connected && Object.keys(window.amap.core.states).length >= 4"
        )
        cdp = context.new_cdp_session(page)
        return context, page, cdp

    def _cdp_touch_drag(self, cdp, x0, y0, x1, y1, steps=12, step_delay=0.015, touch_id=1):
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchStart", "touchPoints": [{"x": x0, "y": y0, "id": touch_id}]},
        )
        for i in range(1, steps + 1):
            frac = i / float(steps)
            cx = x0 + (x1 - x0) * frac
            cy = y0 + (y1 - y0) * frac
            cdp.send(
                "Input.dispatchTouchEvent",
                {"type": "touchMove", "touchPoints": [{"x": cx, "y": cy, "id": touch_id}]},
            )
            if step_delay:
                time.sleep(step_delay)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

    def _cdp_touch_tap(self, cdp, x, y, touch_id=1):
        cdp.send(
            "Input.dispatchTouchEvent",
            {"type": "touchStart", "touchPoints": [{"x": x, "y": y, "id": touch_id}]},
        )
        time.sleep(0.02)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

    def _wait_calls(self, expected_min, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(self.mock_ha_store.get_calls()) >= expected_min:
                return self.mock_ha_store.get_calls()
            time.sleep(0.02)
        return self.mock_ha_store.get_calls()

    def test_vertical_touch_swipe_on_barB_scrolls_sheet_with_zero_service_calls(self):
        for width, height in ((360, 640), (960, 600)):
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, cdp = self._open_map_touch(width, height)
                try:
                    page.evaluate(f'() => window.amap.core.openLightSheet("{FULL_LIGHT_ID}")')
                    page.wait_for_selector("#sheet.show #barB")
                    # Wait for sheet slide-up transition to settle
                    time.sleep(0.25)

                    metrics_before = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            const b = document.getElementById('barB');
                            const r = b.getBoundingClientRect();
                            return {
                                scrollTop: s.scrollTop,
                                scrollHeight: s.scrollHeight,
                                clientHeight: s.clientHeight,
                                barTouchAction: getComputedStyle(b).touchAction,
                                sheetTouchAction: getComputedStyle(s).touchAction,
                                bx: r.left + r.width * 0.5,
                                by: r.top + r.height * 0.5,
                            };
                        }"""
                    )
                    self.assertGreater(
                        metrics_before["scrollHeight"],
                        metrics_before["clientHeight"],
                        f"Expected #sheet to overflow at {width}x{height}",
                    )
                    self.assertEqual(metrics_before["barTouchAction"], "pan-y")
                    self.assertEqual(metrics_before["sheetTouchAction"], "pan-y")
                    self.assertEqual(metrics_before["scrollTop"], 0)

                    self.mock_ha_store.clear_calls()
                    bx = metrics_before["bx"]
                    by = metrics_before["by"]
                    # Swipe vertically upward starting on #barB to scroll #sheet down
                    self._cdp_touch_drag(cdp, bx, by, bx, max(10, by - 140), steps=14, step_delay=0.015)
                    time.sleep(0.25)

                    scroll_after = page.evaluate("() => document.getElementById('sheet').scrollTop")
                    calls = self.mock_ha_store.get_calls()
                    self.assertGreater(
                        scroll_after,
                        20,
                        f"Expected #sheet.scrollTop to increase at {width}x{height}, got {scroll_after}",
                    )
                    self.assertEqual(
                        len(calls),
                        0,
                        f"Vertical swipe on #barB must not send service calls, got {calls}",
                    )
                finally:
                    context.close()

    def test_horizontal_touch_drag_and_tap_on_barB_commit_values(self):
        for width, height in ((360, 640), (960, 600)):
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, cdp = self._open_map_touch(width, height)
                try:
                    page.evaluate(f'() => window.amap.core.openLightSheet("{FULL_LIGHT_ID}")')
                    page.wait_for_selector("#sheet.show #barB")
                    time.sleep(0.25)

                    rect = page.evaluate(
                        """() => {
                            const r = document.getElementById('barB').getBoundingClientRect();
                            return { left: r.left, top: r.top, width: r.width, height: r.height };
                        }"""
                    )
                    cy = rect["top"] + rect["height"] * 0.5

                    # 1. Horizontal touch drag from 20% to 80%
                    self.mock_ha_store.clear_calls()
                    self._cdp_touch_drag(
                        cdp,
                        rect["left"] + rect["width"] * 0.2,
                        cy,
                        rect["left"] + rect["width"] * 0.8,
                        cy,
                        steps=10,
                        step_delay=0.015,
                    )
                    deadline = time.time() + 2.0
                    calls = []
                    while time.time() < deadline:
                        calls = self.mock_ha_store.get_calls()
                        if calls and abs(calls[-1]["data"].get("brightness", 0) - 204) <= 10:
                            break
                        time.sleep(0.02)
                    self.assertGreaterEqual(len(calls), 1)
                    last_call = calls[-1]
                    self.assertEqual(last_call["service"], "turn_on")
                    self.assertEqual(last_call["data"]["entity_id"], FULL_LIGHT_ID)
                    # 80% of 255 ~= 204
                    self.assertAlmostEqual(last_call["data"]["brightness"], 204, delta=10)
                    pct_text = page.locator("#barB .pct").text_content()
                    self.assertIn("%", pct_text)
                    self.assertGreaterEqual(int(pct_text.replace("%", "")), 75)

                    # 2. Stationary touch tap at 30% commits exactly once
                    self.mock_ha_store.clear_calls()
                    self._cdp_touch_tap(cdp, rect["left"] + rect["width"] * 0.3, cy)
                    calls = self._wait_calls(1)
                    time.sleep(0.15)
                    calls = self.mock_ha_store.get_calls()
                    self.assertEqual(len(calls), 1, f"Stationary tap must fire cb once, got {calls}")
                    self.assertEqual(calls[0]["service"], "turn_on")
                    # 30% of 255 ~= 77
                    self.assertAlmostEqual(calls[0]["data"]["brightness"], 77, delta=10)
                finally:
                    context.close()

    def test_mouse_drag_and_room_barR_and_pointercancel_edge_cases(self):
        context, page, cdp = self._open_map_touch(960, 600)
        try:
            # --- Mouse drag and right-click ignore on #barB ---
            page.evaluate(f'() => window.amap.core.openLightSheet("{FULL_LIGHT_ID}")')
            page.wait_for_selector("#sheet.show #barB")
            time.sleep(0.25)

            rect = page.evaluate(
                """() => {
                    const r = document.getElementById('barB').getBoundingClientRect();
                    return { left: r.left, top: r.top, width: r.width, height: r.height };
                }"""
            )
            cy = rect["top"] + rect["height"] * 0.5

            # Right-click must be ignored
            self.mock_ha_store.clear_calls()
            page.mouse.click(rect["left"] + rect["width"] * 0.5, cy, button="right")
            time.sleep(0.1)
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)

            # Primary mouse drag from 25% to 60%
            self.mock_ha_store.clear_calls()
            page.mouse.move(rect["left"] + rect["width"] * 0.25, cy)
            page.mouse.down(button="left")
            page.mouse.move(rect["left"] + rect["width"] * 0.60, cy, steps=5)
            page.mouse.up(button="left")
            deadline = time.time() + 2.0
            calls = []
            while time.time() < deadline:
                calls = self.mock_ha_store.get_calls()
                if calls and abs(calls[-1]["data"].get("brightness", 0) - 153) <= 10:
                    break
                time.sleep(0.02)
            self.assertGreaterEqual(len(calls), 1)
            self.assertAlmostEqual(calls[-1]["data"]["brightness"], 153, delta=10)

            # --- Chrome 56 pointercancel, secondary touch, and stray pointerup ---
            self.mock_ha_store.clear_calls()
            page.evaluate(
                """() => {
                    const b = document.getElementById('barB');
                    const r = b.getBoundingClientRect();
                    const x = r.left + r.width * 0.4;
                    const y = r.top + r.height * 0.5;
                    // Stray pointerup without active gesture
                    b.dispatchEvent(new PointerEvent('pointerup', {
                        pointerId: 99, pointerType: 'touch', clientX: x, clientY: y, bubbles: true
                    }));
                    // Touch pointerdown followed by Chrome 56 pan-y pointercancel
                    b.dispatchEvent(new PointerEvent('pointerdown', {
                        pointerId: 10, pointerType: 'touch', clientX: x, clientY: y, bubbles: true
                    }));
                    b.dispatchEvent(new PointerEvent('pointercancel', {
                        pointerId: 10, pointerType: 'touch', clientX: x, clientY: y - 20, bubbles: true
                    }));
                    // Subsequent pointerup for canceled pointerId must be ignored
                    b.dispatchEvent(new PointerEvent('pointerup', {
                        pointerId: 10, pointerType: 'touch', clientX: x, clientY: y - 20, bubbles: true
                    }));
                }"""
            )
            time.sleep(0.15)
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)

            # Verify slider is not stuck after pointercancel and secondary touch is ignored
            page.evaluate(
                """() => {
                    const b = document.getElementById('barB');
                    const r = b.getBoundingClientRect();
                    const y = r.top + r.height * 0.5;
                    const x1 = r.left + r.width * 0.45;
                    const x2 = r.left + r.width * 0.90;
                    b.dispatchEvent(new PointerEvent('pointerdown', {
                        pointerId: 20, pointerType: 'touch', clientX: x1, clientY: y, bubbles: true
                    }));
                    // Secondary touch while activeId=20 must be ignored
                    b.dispatchEvent(new PointerEvent('pointerdown', {
                        pointerId: 21, pointerType: 'touch', clientX: x2, clientY: y, bubbles: true
                    }));
                    b.dispatchEvent(new PointerEvent('pointerup', {
                        pointerId: 21, pointerType: 'touch', clientX: x2, clientY: y, bubbles: true
                    }));
                }"""
            )
            time.sleep(0.1)
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)

            # Completing primary pointerId=20 commits at 45%
            page.evaluate(
                """() => {
                    const b = document.getElementById('barB');
                    const r = b.getBoundingClientRect();
                    const y = r.top + r.height * 0.5;
                    const x1 = r.left + r.width * 0.45;
                    b.dispatchEvent(new PointerEvent('pointerup', {
                        pointerId: 20, pointerType: 'touch', clientX: x1, clientY: y, bubbles: true
                    }));
                }"""
            )
            calls = self._wait_calls(1)
            self.assertEqual(len(calls), 1)
            self.assertAlmostEqual(calls[0]["data"]["brightness"], 115, delta=10)

            # --- Room sheet #barR live preview (#pR) and cbUp commit ---
            expected_room_lamps = page.evaluate(
                '() => window.amap.core.roomLights("living_room").filter((l) => window.amap.core.live(l.e)).length'
            )
            self.assertGreater(expected_room_lamps, 0)
            page.evaluate('() => window.amap.core.openRoomSheet("living_room")')
            page.wait_for_selector("#sheet.show #barR")
            time.sleep(0.25)

            rect_r = page.evaluate(
                """() => {
                    const r = document.getElementById('barR').getBoundingClientRect();
                    return { left: r.left, top: r.top, width: r.width, height: r.height };
                }"""
            )
            cy_r = rect_r["top"] + rect_r["height"] * 0.5

            # Touch horizontal drag on #barR to 50%
            self.mock_ha_store.clear_calls()
            self._cdp_touch_drag(
                cdp,
                rect_r["left"] + rect_r["width"] * 0.2,
                cy_r,
                rect_r["left"] + rect_r["width"] * 0.5,
                cy_r,
                steps=8,
                step_delay=0.015,
            )
            calls = self._wait_calls(expected_room_lamps)
            self.assertEqual(len(calls), expected_room_lamps)
            self.assertEqual(page.locator("#pR").text_content(), "50%")
            for c in calls:
                self.assertEqual(c["service"], "turn_on")
                self.assertAlmostEqual(c["data"]["brightness"], 128, delta=8)

            # Stationary touch tap on #barR at 25% updates #pR and commits roomAction
            self.mock_ha_store.clear_calls()
            self._cdp_touch_tap(cdp, rect_r["left"] + rect_r["width"] * 0.25, cy_r)
            calls = self._wait_calls(expected_room_lamps)
            self.assertEqual(len(calls), expected_room_lamps)
            self.assertEqual(page.locator("#pR").text_content(), "25%")
            for c in calls:
                self.assertEqual(c["service"], "turn_on")
                self.assertAlmostEqual(c["data"]["brightness"], 64, delta=8)
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
