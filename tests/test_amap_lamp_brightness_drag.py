import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class MockHAStateServer:
    """Minimal in-process mock Home Assistant REST API for lamp brightness drag tests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset()

    def reset(self, brightness=153, state="on", supported_color_modes=None, extra_states=None):
        with self.lock:
            self.service_calls = []
            attrs = {
                "friendly_name": "Living 1",
                "supported_color_modes": (
                    list(supported_color_modes)
                    if supported_color_modes is not None
                    else ["brightness"]
                ),
            }
            if state == "on" and brightness is not None:
                attrs["brightness"] = brightness
            self.states = {
                "light.living_room_lr1": {
                    "entity_id": "light.living_room_lr1",
                    "state": state,
                    "attributes": attrs,
                }
            }
            if extra_states:
                for st in extra_states:
                    self.states[st["entity_id"]] = json.loads(json.dumps(st))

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
                        self._send_json(404, {"message": "Entity not found"})
                    else:
                        self._send_json(200, st)
                    return
                self._send_json(404, {"message": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                if self.path in ("/api/services/light/turn_on", "/api/services/switch/turn_on"):
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "path": self.path, "data": data}
                        )
                        eid = data.get("entity_id")
                        if eid in store.states:
                            store.states[eid]["state"] = "on"
                            if "brightness" in data:
                                store.states[eid]["attributes"]["brightness"] = data["brightness"]
                    self._send_json(200, [])
                    return
                if self.path in ("/api/services/light/turn_off", "/api/services/switch/turn_off"):
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_off", "path": self.path, "data": data}
                        )
                        eid = data.get("entity_id")
                        if eid in store.states:
                            store.states[eid]["state"] = "off"
                            store.states[eid]["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return
                self._send_json(404, {"message": "Unknown service"})

        return Handler


class TestAmapLampBrightnessDrag(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_bright_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_BRIGHT\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-bright"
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
        self.mock_ha_store.reset(brightness=153, state="on")

    def _open_map_page(self, wait_entity="light.living_room_lr1"):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(
            """(eid) => Boolean(
                window.amap &&
                window.amap.core &&
                window.amap.core.svg &&
                window.amap.core.ha &&
                window.amap.core.ha.connected &&
                window.amap.core.gLamps &&
                window.amap.core.gLamps.querySelector(`g[data-light="${eid}"]`)
            )""",
            arg=wait_entity,
        )
        return context, page

    def _lamp_center(self, page, entity_id="light.living_room_lr1"):
        return page.evaluate(
            """(eid) => {
                const g = window.amap.core.gLamps.querySelector(`g[data-light="${eid}"]`);
                const r = g.getBoundingClientRect();
                return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
            }""",
            entity_id,
        )

    def _wait_for_service_calls(self, min_count=1, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            calls = self.mock_ha_store.get_calls()
            if len(calls) >= min_count:
                return calls
            time.sleep(0.05)
        return self.mock_ha_store.get_calls()

    def test_smooth_vertical_lamp_drag_enters_bright_mode_and_updates_brightness(self):
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            vb_before = page.evaluate("() => Object.assign({}, window.amap.core.VB)")

            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()

            # Smooth 60px vertical drag upward in 3px steps (crosses 8px at dy=-9px).
            for dy in range(3, 63, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const arc = core.gLamps.querySelector('g[data-light="light.living_room_lr1"] .dragarc');
                    return {
                        mode: core.act ? core.act.mode : null,
                        ringOn: core.ringOn,
                        ringPct: core.ringPct,
                        hasArc: Boolean(arc),
                        dasharray: arc ? arc.getAttribute("stroke-dasharray") : null,
                        hint: core.el("#hint").textContent,
                        vb: Object.assign({}, core.VB),
                    };
                }"""
            )

            self.assertEqual(mid["mode"], "bright")
            self.assertTrue(mid["ringOn"])
            self.assertIsNotNone(mid["ringPct"])
            self.assertGreater(mid["ringPct"], 60)
            self.assertTrue(mid["hasArc"])
            self.assertIsNotNone(mid["dasharray"])
            self.assertIn("%", mid["hint"])
            self.assertEqual(mid["vb"]["x"], vb_before["x"])
            self.assertEqual(mid["vb"]["y"], vb_before["y"])

            page.mouse.up()

            calls = self._wait_for_service_calls(1)
            self.assertEqual(len(calls), 1, f"Expected 1 turn_on call, got {calls}")
            self.assertEqual(calls[0]["service"], "turn_on")
            self.assertEqual(calls[0]["data"]["entity_id"], "light.living_room_lr1")
            expected_brightness = max(1, round(mid["ringPct"] * 2.55))
            self.assertEqual(calls[0]["data"]["brightness"], expected_brightness)

            after = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    return {
                        ringOn: core.ringOn,
                        arcCount: core.gLamps.querySelectorAll(".dragarc").length,
                        vb: Object.assign({}, core.VB),
                    };
                }"""
            )
            self.assertFalse(after["ringOn"])
            self.assertEqual(after["arcCount"], 0)
            self.assertEqual(after["vb"]["x"], vb_before["x"])
            self.assertEqual(after["vb"]["y"], vb_before["y"])
        finally:
            context.close()

    def test_horizontal_lamp_drag_still_pans_without_brightness_call(self):
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            vb_before = page.evaluate("() => Object.assign({}, window.amap.core.VB)")

            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for dx in range(3, 63, 3):
                page.mouse.move(pos["x"] + dx, pos["y"])

            mid = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    return {
                        mode: core.act ? core.act.mode : null,
                        ringOn: core.ringOn,
                        arcCount: core.gLamps.querySelectorAll(".dragarc").length,
                        vb: Object.assign({}, core.VB),
                    };
                }"""
            )
            page.mouse.up()
            page.wait_for_timeout(150)

            self.assertEqual(mid["mode"], "pan")
            self.assertFalse(mid["ringOn"])
            self.assertEqual(mid["arcCount"], 0)
            self.assertNotEqual(mid["vb"]["x"], vb_before["x"])
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
        finally:
            context.close()

    def test_45_degree_diagonal_lamp_drag_falls_through_to_pan(self):
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for step in range(3, 33, 3):
                page.mouse.move(pos["x"] + step, pos["y"] - step)

            mode = page.evaluate("() => window.amap.core.act ? window.amap.core.act.mode : null")
            page.mouse.up()
            page.wait_for_timeout(150)

            self.assertEqual(mode, "pan")
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
        finally:
            context.close()

    def test_short_tap_under_8px_still_toggles_lamp(self):
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            page.mouse.move(pos["x"], pos["y"] - 4)
            page.mouse.up()

            calls = self._wait_for_service_calls(1)
            self.assertEqual(len(calls), 1, f"Expected 1 turn_off toggle call, got {calls}")
            self.assertEqual(calls[0]["service"], "turn_off")
            self.assertEqual(calls[0]["data"]["entity_id"], "light.living_room_lr1")
        finally:
            context.close()

    def test_edit_mode_vertical_lamp_drag_enters_move_mode(self):
        context, page = self._open_map_page()
        try:
            page.evaluate("() => window.amap.core.setEdit(true)")
            pos = self._lamp_center(page)
            before_lamp = page.evaluate(
                """() => {
                    const l = window.amap.core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    return { x: l.x, y: l.y };
                }"""
            )

            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for dy in range(3, 48, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const l = core.L.lights.find((x) => x.e === "light.living_room_lr1");
                    return {
                        mode: core.act ? core.act.mode : null,
                        ringOn: core.ringOn,
                        x: l.x,
                        y: l.y,
                    };
                }"""
            )
            page.mouse.up()
            page.wait_for_timeout(150)

            self.assertEqual(mid["mode"], "move")
            self.assertFalse(mid["ringOn"])
            self.assertLess(mid["y"], before_lamp["y"])
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
        finally:
            context.close()

    def test_vertical_upward_drag_on_off_lamp_seeds_from_zero(self):
        self.mock_ha_store.reset(brightness=None, state="off")
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            vb_before = page.evaluate("() => Object.assign({}, window.amap.core.VB)")

            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            b0 = page.evaluate("() => window.amap.core.act ? window.amap.core.act.b0 : null")
            self.assertEqual(b0, 0)

            for dy in range(3, 63, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const arc = core.gLamps.querySelector('g[data-light="light.living_room_lr1"] .dragarc');
                    return {
                        mode: core.act ? core.act.mode : null,
                        ringOn: core.ringOn,
                        ringPct: core.ringPct,
                        hasArc: Boolean(arc),
                        vb: Object.assign({}, core.VB),
                    };
                }"""
            )
            self.assertEqual(mid["mode"], "bright")
            self.assertTrue(mid["ringOn"])
            self.assertTrue(mid["hasArc"])
            self.assertGreater(mid["ringPct"], 0)
            self.assertLess(mid["ringPct"], 100)
            self.assertEqual(mid["vb"]["x"], vb_before["x"])
            self.assertEqual(mid["vb"]["y"], vb_before["y"])

            page.mouse.up()

            calls = self._wait_for_service_calls(1)
            self.assertEqual(len(calls), 1, f"Expected 1 turn_on call, got {calls}")
            self.assertEqual(calls[0]["service"], "turn_on")
            self.assertEqual(calls[0]["data"]["entity_id"], "light.living_room_lr1")
            expected_brightness = max(1, round(mid["ringPct"] * 2.55))
            self.assertEqual(calls[0]["data"]["brightness"], expected_brightness)
        finally:
            context.close()

    def test_vertical_drag_on_unreachable_lamp_falls_through_to_pan(self):
        self.mock_ha_store.reset(brightness=None, state="unavailable")
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            vb_before = page.evaluate("() => Object.assign({}, window.amap.core.VB)")

            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for dy in range(3, 63, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    return {
                        mode: core.act ? core.act.mode : null,
                        ringOn: core.ringOn,
                        arcCount: core.gLamps.querySelectorAll(".dragarc").length,
                        vb: Object.assign({}, core.VB),
                    };
                }"""
            )
            page.mouse.up()
            page.wait_for_timeout(150)

            self.assertEqual(mid["mode"], "pan")
            self.assertFalse(mid["ringOn"])
            self.assertEqual(mid["arcCount"], 0)
            self.assertNotEqual(mid["vb"]["y"], vb_before["y"])
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
        finally:
            context.close()

    def test_vertical_drag_on_non_dimmable_switch_falls_through_to_pan(self):
        sw_id = "switch.kitchen_kettle"
        self.mock_ha_store.reset(
            brightness=153,
            state="on",
            extra_states=[
                {
                    "entity_id": sw_id,
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Kitchen Kettle",
                        "suggested_area": "kitchen",
                    },
                }
            ],
        )
        context, page = self._open_map_page(wait_entity=sw_id)
        try:
            pos = self._lamp_center(page, entity_id=sw_id)
            vb_before = page.evaluate("() => Object.assign({}, window.amap.core.VB)")

            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for dy in range(3, 63, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    return {
                        mode: core.act ? core.act.mode : null,
                        ringOn: core.ringOn,
                        arcCount: core.gLamps.querySelectorAll(".dragarc").length,
                        vb: Object.assign({}, core.VB),
                    };
                }"""
            )
            page.mouse.up()
            page.wait_for_timeout(150)

            self.assertEqual(mid["mode"], "pan")
            self.assertFalse(mid["ringOn"])
            self.assertEqual(mid["arcCount"], 0)
            self.assertNotEqual(mid["vb"]["y"], vb_before["y"])
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
        finally:
            context.close()

    def test_mid_drag_lamp_removal_cancels_ring_without_errors(self):
        context, page = self._open_map_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        try:
            pos = self._lamp_center(page)
            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for dy in range(3, 30, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid_before = page.evaluate(
                """() => ({
                    mode: window.amap.core.act ? window.amap.core.act.mode : null,
                    ringOn: window.amap.core.ringOn,
                })"""
            )
            self.assertEqual(mid_before["mode"], "bright")
            self.assertTrue(mid_before["ringOn"])

            # Simulate async layout replacement removing the lamp mid-drag
            page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.L.lights = core.L.lights.filter((x) => x.e !== "light.living_room_lr1");
                }"""
            )

            for dy in range(33, 63, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            mid_after = page.evaluate(
                """() => ({
                    ringOn: window.amap.core.ringOn,
                    ringPct: window.amap.core.ringPct,
                    arcCount: window.amap.core.gLamps.querySelectorAll(".dragarc").length,
                })"""
            )
            page.mouse.up()
            page.wait_for_timeout(150)

            self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
            self.assertFalse(mid_after["ringOn"])
            self.assertIsNone(mid_after["ringPct"])
            self.assertEqual(mid_after["arcCount"], 0)
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
        finally:
            context.close()

    def test_mid_drag_unreachable_skips_service_call_on_release(self):
        context, page = self._open_map_page()
        try:
            pos = self._lamp_center(page)
            page.mouse.move(pos["x"], pos["y"])
            page.mouse.down()
            for dy in range(3, 48, 3):
                page.mouse.move(pos["x"], pos["y"] - dy)

            page.evaluate(
                """() => {
                    const st = window.amap.core.states["light.living_room_lr1"];
                    if (st) st.state = "unavailable";
                }"""
            )
            page.mouse.up()
            page.wait_for_timeout(150)

            after = page.evaluate(
                """() => ({
                    ringOn: window.amap.core.ringOn,
                    ringPct: window.amap.core.ringPct,
                    arcCount: window.amap.core.gLamps.querySelectorAll(".dragarc").length,
                })"""
            )
            self.assertFalse(after["ringOn"])
            self.assertIsNone(after["ringPct"])
            self.assertEqual(after["arcCount"], 0)
            self.assertEqual(len(self.mock_ha_store.get_calls()), 0)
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
