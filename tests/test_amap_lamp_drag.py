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

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class MockHAStateServer:
    """Minimal in-process mock Home Assistant REST API for lamp drag tests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset()

    def reset(self, state="on", brightness=180):
        with self.lock:
            attrs = {"friendly_name": "Living 1", "supported_color_modes": ["brightness"]}
            if state == "on":
                attrs["brightness"] = brightness
            self.states = {
                "light.living_room_lr1": {
                    "entity_id": "light.living_room_lr1",
                    "state": state,
                    "attributes": attrs,
                }
            }
            self.service_calls = []

    def get_service_calls(self):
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
                        self._send_json(404, {"message": "Entity not found"})
                    else:
                        self._send_json(200, st)
                    return
                self._send_json(404, {"message": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                eid = data.get("entity_id")
                if self.path == "/api/services/light/turn_on":
                    with store.lock:
                        store.service_calls.append({"service": "turn_on", "data": data})
                        if eid in store.states:
                            store.states[eid]["state"] = "on"
                            if "brightness" in data:
                                store.states[eid]["attributes"]["brightness"] = data["brightness"]
                    self._send_json(200, [])
                    return
                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        store.service_calls.append({"service": "turn_off", "data": data})
                        if eid in store.states:
                            store.states[eid]["state"] = "off"
                            store.states[eid]["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return
                self._send_json(404, {"message": "Not found"})

        return Handler


class TestAmapLampDrag(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_lamp_drag_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_LAMP_DRAG\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-lamp-drag"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha_store = MockHAStateServer()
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
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def setUp(self):
        self.mock_ha_store.reset(state="on", brightness=180)

    def _open_map_page(self):
        context = self.browser.new_context(viewport={"width": 960, "height": 600})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(
            """() => {
                if (!window.amap || !window.amap.core || !window.amap.core.svg) return false;
                if (!window.amap.bridge || !window.amap.bridge.connected) return false;
                const g = document.querySelector('g[data-light="light.living_room_lr1"]');
                return Boolean(g && window.amap.core.states && window.amap.core.states["light.living_room_lr1"]);
            }"""
        )
        return context, page

    def _run_smooth_drag(self, page, pointer_type, step_x, step_y, steps, pointer_id=1):
        return page.evaluate(
            """({ pointerType, stepX, stepY, steps, pointerId }) => {
                const core = window.amap.core;
                const lamp = document.querySelector('g[data-light="light.living_room_lr1"]');
                const rect = lamp.getBoundingClientRect();
                const sx = rect.left + rect.width / 2;
                const sy = rect.top + rect.height / 2;
                const vbBefore = core.svg.getAttribute("viewBox");

                lamp.dispatchEvent(new PointerEvent("pointerdown", {
                    bubbles: true,
                    cancelable: true,
                    pointerId,
                    pointerType,
                    button: 0,
                    buttons: 1,
                    clientX: sx,
                    clientY: sy,
                }));

                let cx = sx;
                let cy = sy;
                for (let i = 1; i <= steps; i++) {
                    cx = sx + stepX * i;
                    cy = sy + stepY * i;
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        cancelable: true,
                        pointerId,
                        pointerType,
                        button: 0,
                        buttons: 1,
                        clientX: cx,
                        clientY: cy,
                    }));
                }

                const midMode = core.act ? core.act.mode : null;
                const midDragArcCount = document.querySelectorAll(".dragarc").length;
                const midRingPct = core.ringPct;
                const midHint = document.querySelector("#hint").textContent;
                const vbDuring = core.svg.getAttribute("viewBox");

                core.svg.dispatchEvent(new PointerEvent("pointerup", {
                    bubbles: true,
                    cancelable: true,
                    pointerId,
                    pointerType,
                    button: 0,
                    buttons: 0,
                    clientX: cx,
                    clientY: cy,
                }));

                return {
                    vbBefore,
                    vbDuring,
                    vbAfter: core.svg.getAttribute("viewBox"),
                    midMode,
                    midDragArcCount,
                    midRingPct,
                    midHint,
                    afterDragArcCount: document.querySelectorAll(".dragarc").length,
                    afterHint: document.querySelector("#hint").textContent,
                };
            }""",
            {
                "pointerType": pointer_type,
                "stepX": step_x,
                "stepY": step_y,
                "steps": steps,
                "pointerId": pointer_id,
            },
        )

    def test_smooth_vertical_touch_drag_enters_brightness_without_panning(self):
        context, page = self._open_map_page()
        try:
            # 2px steps down to 40px (dimming from ~71% downward)
            res = self._run_smooth_drag(page, "touch", 0, 2, 20, pointer_id=11)
            self.assertEqual(res["midMode"], "bright")
            self.assertEqual(res["midDragArcCount"], 1)
            self.assertIsNotNone(res["midRingPct"])
            self.assertLess(res["midRingPct"], 71)
            self.assertIn("release to apply", res["midHint"])
            self.assertEqual(res["vbDuring"], res["vbBefore"])
            self.assertEqual(res["vbAfter"], res["vbBefore"])
            self.assertEqual(res["afterDragArcCount"], 0)

            page.wait_for_timeout(150)
            calls = self.mock_ha_store.get_service_calls()
            self.assertTrue(
                any(
                    c["service"] == "turn_on"
                    and c["data"].get("entity_id") == "light.living_room_lr1"
                    and "brightness" in c["data"]
                    for c in calls
                ),
                f"Expected light/turn_on with brightness after drag release, got: {calls}",
            )
        finally:
            context.close()

    def test_smooth_vertical_mouse_drag_enters_brightness_without_panning(self):
        context, page = self._open_map_page()
        try:
            # 2px steps up to -40px (brightening from ~71% upward)
            res = self._run_smooth_drag(page, "mouse", 0, -2, 20, pointer_id=12)
            self.assertEqual(res["midMode"], "bright")
            self.assertEqual(res["midDragArcCount"], 1)
            self.assertIsNotNone(res["midRingPct"])
            self.assertGreater(res["midRingPct"], 71)
            self.assertIn("release to apply", res["midHint"])
            self.assertEqual(res["vbDuring"], res["vbBefore"])
            self.assertEqual(res["vbAfter"], res["vbBefore"])
            self.assertEqual(res["afterDragArcCount"], 0)

            page.wait_for_timeout(150)
            calls = self.mock_ha_store.get_service_calls()
            self.assertTrue(
                any(
                    c["service"] == "turn_on"
                    and c["data"].get("entity_id") == "light.living_room_lr1"
                    and "brightness" in c["data"]
                    for c in calls
                ),
                f"Expected light/turn_on with brightness after mouse drag release, got: {calls}",
            )
        finally:
            context.close()

    def test_horizontal_and_diagonal_45deg_lamp_drags_still_pan(self):
        context, page = self._open_map_page()
        try:
            horiz = self._run_smooth_drag(page, "touch", 2, 0, 20, pointer_id=13)
            self.assertEqual(horiz["midMode"], "pan")
            self.assertEqual(horiz["midDragArcCount"], 0)
            self.assertNotEqual(horiz["vbDuring"], horiz["vbBefore"])

            # Reset viewBox and test exact 45-degree diagonal (|dy| === |dx|)
            page.evaluate("() => window.amap.core.homeVB()")
            diag = self._run_smooth_drag(page, "mouse", 2, 2, 15, pointer_id=14)
            self.assertEqual(diag["midMode"], "pan")
            self.assertEqual(diag["midDragArcCount"], 0)
            self.assertNotEqual(diag["vbDuring"], diag["vbBefore"])
        finally:
            context.close()

    def test_short_tap_still_toggles_lamp(self):
        context, page = self._open_map_page()
        try:
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const lamp = document.querySelector('g[data-light="light.living_room_lr1"]');
                    const rect = lamp.getBoundingClientRect();
                    const sx = rect.left + rect.width / 2;
                    const sy = rect.top + rect.height / 2;
                    const vbBefore = core.svg.getAttribute("viewBox");

                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 15,
                        pointerType: "touch",
                        button: 0,
                        buttons: 1,
                        clientX: sx,
                        clientY: sy,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 15,
                        pointerType: "touch",
                        button: 0,
                        buttons: 1,
                        clientX: sx,
                        clientY: sy + 3,
                    }));
                    core.svg.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 15,
                        pointerType: "touch",
                        button: 0,
                        buttons: 0,
                        clientX: sx,
                        clientY: sy + 3,
                    }));
                    return {
                        vbBefore,
                        vbAfter: core.svg.getAttribute("viewBox"),
                        dragArcCount: document.querySelectorAll(".dragarc").length,
                    };
                }"""
            )
            self.assertEqual(res["vbAfter"], res["vbBefore"])
            self.assertEqual(res["dragArcCount"], 0)
            page.wait_for_timeout(150)
            calls = self.mock_ha_store.get_service_calls()
            self.assertTrue(
                any(
                    c["service"] == "turn_off"
                    and c["data"].get("entity_id") == "light.living_room_lr1"
                    for c in calls
                ),
                f"Expected short tap on lit lamp to call turn_off, got: {calls}",
            )
        finally:
            context.close()

    def test_touch_long_press_480ms_opens_light_sheet(self):
        context, page = self._open_map_page()
        try:
            page.evaluate(
                """() => {
                    const lamp = document.querySelector('g[data-light="light.living_room_lr1"]');
                    const rect = lamp.getBoundingClientRect();
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        cancelable: true,
                        pointerId: 16,
                        pointerType: "touch",
                        button: 0,
                        buttons: 1,
                        clientX: rect.left + rect.width / 2,
                        clientY: rect.top + rect.height / 2,
                    }));
                }"""
            )
            page.wait_for_function(
                """() => {
                    const sheet = document.querySelector("#sheet");
                    return Boolean(sheet && sheet.classList.contains("show") && window.amap.core.sheetE === "light.living_room_lr1");
                }""",
                timeout=2000,
            )
            state = page.evaluate(
                """() => ({
                    sheetE: window.amap.core.sheetE,
                    sheetHtml: document.querySelector("#sheet").textContent,
                    dragArcCount: document.querySelectorAll(".dragarc").length,
                })"""
            )
            self.assertEqual(state["sheetE"], "light.living_room_lr1")
            self.assertIn("Living 1", state["sheetHtml"])
            self.assertEqual(state["dragArcCount"], 0)
            self.assertEqual(self.mock_ha_store.get_service_calls(), [])
        finally:
            context.close()

    def test_edit_mode_vertical_lamp_drag_moves_lamp_instead_of_bright(self):
        context, page = self._open_map_page()
        try:
            page.click("#bEdit")
            res = self._run_smooth_drag(page, "mouse", 0, 2, 20, pointer_id=17)
            self.assertEqual(res["midMode"], "move")
            self.assertEqual(res["midDragArcCount"], 0)
        finally:
            context.close()

    def test_chrome56_syntax_compatibility(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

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
        self.assertIsNone(re.search(r"\?\.", scanned), "Optional chaining (?.) is not supported in Chrome 56")
        self.assertIsNone(re.search(r"\?\?", scanned), "Nullish coalescing (??) is not supported in Chrome 56")


if __name__ == "__main__":
    unittest.main()
