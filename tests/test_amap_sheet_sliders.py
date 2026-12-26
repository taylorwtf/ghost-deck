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

KNOWN_LIGHTS = [
    ("light.living_room_lr1", "Living 1", ["color_temp", "hs"]),
    ("light.living_room_lr2", "Living 2", ["brightness"]),
    ("light.living_room_lr3", "Living 3", ["brightness"]),
    ("light.living_room_hue_lightstrip_plus_1", "Strip", ["color_temp", "hs"]),
    ("light.kitchen_ki1", "Kitchen 1", ["brightness"]),
    ("light.kitchen_ki2", "Kitchen 2", ["brightness"]),
    ("light.kitchen_ki3", "Kitchen 3", ["brightness"]),
    ("light.kitchen_ki4", "Kitchen 4", ["brightness"]),
    ("light.office_office_1", "Office 1", ["brightness"]),
    ("light.office_office_2", "Office 2", ["brightness"]),
    ("light.office_office_3", "Office 3", ["brightness"]),
    ("light.office_office_4", "Office 4", ["brightness"]),
    ("light.bedroom_be1", "Bed 1", ["brightness"]),
    ("light.bedroom_be2", "Bed 2", ["brightness"]),
    ("light.bedroom_be3", "Bed 3", ["brightness"]),
    ("light.bedroom_be4", "Bed 4", ["brightness"]),
    ("light.hallway_hall", "Hall", ["brightness"]),
]


class MockHAStateServer:
    """In-process mock Home Assistant REST API tracking all service calls."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset_states()

    def reset_states(self, all_on=True, brightness=180):
        with self.lock:
            self.states = {}
            self.service_calls = []
            for eid, name, modes in KNOWN_LIGHTS:
                attrs = {"friendly_name": name, "supported_color_modes": list(modes)}
                if all_on:
                    attrs["brightness"] = brightness
                    if "color_temp" in modes:
                        attrs["color_temp_kelvin"] = 3500
                    if "hs" in modes:
                        attrs["hs_color"] = [120, 60]
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "on" if all_on else "off",
                    "attributes": attrs,
                }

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
                if self.path == "/api/services/light/turn_on":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "path": self.path, "data": data, "status": 200}
                        )
                        st = store.states.get(data.get("entity_id"))
                        if st is not None:
                            st["state"] = "on"
                            if "brightness" in data:
                                st["attributes"]["brightness"] = data["brightness"]
                            elif "brightness" not in st["attributes"]:
                                st["attributes"]["brightness"] = 255
                            if "kelvin" in data:
                                st["attributes"]["color_temp_kelvin"] = data["kelvin"]
                            if "hs_color" in data:
                                st["attributes"]["hs_color"] = data["hs_color"]
                    self._send_json(200, [])
                    return
                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_off", "path": self.path, "data": data, "status": 200}
                        )
                        st = store.states.get(data.get("entity_id"))
                        if st is not None:
                            st["state"] = "off"
                            st["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return
                self._send_json(404, {"message": "Unknown service"})

        return Handler


class TestAmapSheetSliders(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_sliders_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_SLIDERS\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-sheet-sliders"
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

    def _open_map_page(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amapIntent)")
        page.wait_for_function(
            "() => window.amap.bridge && window.amap.bridge.connected && Object.keys(window.amap.core.states).length >= 17"
        )
        return context, page

    def test_bindbar_stray_pointerup_mismatched_pointer_and_pointercancel(self):
        self.mock_ha_store.reset_states(all_on=True, brightness=180)
        context, page = self._open_map_page()
        try:
            # 1. Stray pointerup on #barB (light sheet) without pointerdown -> 0 commands
            page.evaluate('() => window.amap.core.openLightSheet("light.kitchen_ki1")')
            page.evaluate(
                """() => {
                    const bar = document.querySelector("#barB");
                    bar.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, pointerId: 7, clientX: 200 }));
                }"""
            )
            page.wait_for_timeout(100)
            with self.mock_ha_store.lock:
                self.assertEqual(len(self.mock_ha_store.service_calls), 0)

            # 2. Stray pointerup on #barR (room sheet) without pointerdown -> 0 commands
            page.evaluate('() => window.amap.core.openRoomSheet("kitchen")')
            page.evaluate(
                """() => {
                    const bar = document.querySelector("#barR");
                    bar.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, pointerId: 9, clientX: 200 }));
                }"""
            )
            page.wait_for_timeout(100)
            with self.mock_ha_store.lock:
                self.assertEqual(len(self.mock_ha_store.service_calls), 0)

            # 3. Mismatched pointerId on pointermove/pointerup/pointercancel is ignored,
            #    while pointercancel on active pointer clears drag without dispatching.
            res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.openRoomSheet("kitchen");
                    const bar = document.querySelector("#barR");
                    const r = bar.getBoundingClientRect();
                    const origRoomAction = core.roomAction.bind(core);
                    const actions = [];
                    core.roomAction = (...args) => { actions.push(args); return Promise.resolve(); };
                    try {
                        bar.dispatchEvent(new PointerEvent("pointerdown", {
                            bubbles: true, pointerId: 11, buttons: 1, clientX: r.left + r.width * 0.2
                        }));
                        const pctAfterDown = document.querySelector("#pR").textContent;
                        // Mismatched move, up, cancel must be ignored
                        bar.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, pointerId: 22, buttons: 1, clientX: r.left + r.width * 0.9
                        }));
                        bar.dispatchEvent(new PointerEvent("pointerup", {
                            bubbles: true, pointerId: 22, buttons: 0, clientX: r.left + r.width * 0.9
                        }));
                        bar.dispatchEvent(new PointerEvent("pointercancel", {
                            bubbles: true, pointerId: 22
                        }));
                        const stillDragging = Boolean(bar._dragging);
                        const pctAfterMismatch = document.querySelector("#pR").textContent;
                        // Active pointercancel clears drag without calling cbUp
                        bar.dispatchEvent(new PointerEvent("pointercancel", {
                            bubbles: true, pointerId: 11
                        }));
                        const draggingAfterCancel = Boolean(bar._dragging);
                        // Subsequent pointerup after cancel must be a no-op
                        bar.dispatchEvent(new PointerEvent("pointerup", {
                            bubbles: true, pointerId: 11, buttons: 0, clientX: r.left + r.width * 0.2
                        }));
                        return {
                            pctAfterDown,
                            stillDragging,
                            pctAfterMismatch,
                            draggingAfterCancel,
                            actionCount: actions.length,
                        };
                    } finally {
                        core.roomAction = origRoomAction;
                    }
                }"""
            )
            self.assertEqual(res["pctAfterDown"], "20%")
            self.assertTrue(res["stillDragging"])
            self.assertEqual(res["pctAfterMismatch"], "20%")
            self.assertFalse(res["draggingAfterCancel"])
            self.assertEqual(res["actionCount"], 0)
        finally:
            context.close()

    def test_bindbar_single_tap_dedup_throttled_drag_flush_and_zero_width_noop(self):
        self.mock_ha_store.reset_states(all_on=True, brightness=180)
        context, page = self._open_map_page()
        try:
            # 1. Single tap on #barB sends exactly 1 HA service call (not 2)
            page.evaluate('() => window.amap.core.openLightSheet("light.kitchen_ki1")')
            page.evaluate(
                """() => {
                    const bar = document.querySelector("#barB");
                    const r = bar.getBoundingClientRect();
                    const x = r.left + r.width * 0.5;
                    bar.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, pointerId: 3, buttons: 1, clientX: x }));
                    bar.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, pointerId: 3, buttons: 0, clientX: x }));
                }"""
            )
            page.wait_for_function(
                '() => window.amap.core.brightness("light.kitchen_ki1") === 50'
            )
            page.wait_for_timeout(100)
            with self.mock_ha_store.lock:
                calls = list(self.mock_ha_store.service_calls)
            self.assertEqual(len(calls), 1, f"Expected 1 HA call per tap, got {calls}")
            self.assertEqual(calls[0]["service"], "turn_on")
            self.assertEqual(calls[0]["data"]["brightness"], 127)

            # 2. Throttled drag on #barB flushes final value on pointerup
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            drag_res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.openLightSheet("light.kitchen_ki2");
                    const bar = document.querySelector("#barB");
                    const r = bar.getBoundingClientRect();
                    const dispatched = [];
                    const origTurnOn = core.turnOn.bind(core);
                    core.turnOn = (e, v) => { dispatched.push(v); return Promise.resolve(true); };
                    try {
                        bar.dispatchEvent(new PointerEvent("pointerdown", {
                            bubbles: true, pointerId: 4, buttons: 1, clientX: r.left + r.width * 0.2
                        }));
                        // Move immediately within the 200ms throttle window
                        bar.dispatchEvent(new PointerEvent("pointermove", {
                            bubbles: true, pointerId: 4, buttons: 1, clientX: r.left + r.width * 0.8
                        }));
                        const duringDragCount = dispatched.length;
                        bar.dispatchEvent(new PointerEvent("pointerup", {
                            bubbles: true, pointerId: 4, buttons: 0, clientX: r.left + r.width * 0.8
                        }));
                        return {
                            duringDragCount,
                            dispatched,
                            fillWidth: bar.querySelector(".fill").style.width,
                            pctText: bar.querySelector(".pct").textContent,
                        };
                    } finally {
                        core.turnOn = origTurnOn;
                    }
                }"""
            )
            self.assertEqual(drag_res["duringDragCount"], 1)
            self.assertEqual(drag_res["dispatched"], [20, 80])
            self.assertEqual(drag_res["fillWidth"], "80%")
            self.assertEqual(drag_res["pctText"], "80%")

            # 3. Zero-width bar is a complete no-op (never writes NaN% or fires callbacks)
            zero_res = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.openLightSheet("light.kitchen_ki3");
                    const bar = document.querySelector("#barB");
                    const beforeWidth = bar.querySelector(".fill").style.width;
                    const beforePct = bar.querySelector(".pct").textContent;
                    bar.getBoundingClientRect = () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 });
                    const calls = [];
                    const origTurnOn = core.turnOn.bind(core);
                    const origCall = core.call.bind(core);
                    core.turnOn = (...a) => { calls.push(["turnOn", a]); return Promise.resolve(true); };
                    core.call = (...a) => { calls.push(["call", a]); return Promise.resolve(true); };
                    try {
                        bar.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, pointerId: 5, buttons: 1, clientX: 50 }));
                        bar.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, pointerId: 5, buttons: 1, clientX: 100 }));
                        bar.dispatchEvent(new PointerEvent("pointerup", { bubbles: true, pointerId: 5, buttons: 0, clientX: 100 }));
                        return {
                            beforeWidth,
                            beforePct,
                            afterWidth: bar.querySelector(".fill").style.width,
                            afterPct: bar.querySelector(".pct").textContent,
                            dragging: Boolean(bar._dragging),
                            callCount: calls.length,
                        };
                    } finally {
                        core.turnOn = origTurnOn;
                        core.call = origCall;
                    }
                }"""
            )
            self.assertEqual(zero_res["afterWidth"], zero_res["beforeWidth"])
            self.assertEqual(zero_res["afterPct"], zero_res["beforePct"])
            self.assertNotIn("NaN", zero_res["afterWidth"])
            self.assertNotIn("NaN", zero_res["afterPct"])
            self.assertFalse(zero_res["dragging"])
            self.assertEqual(zero_res["callCount"], 0)
        finally:
            context.close()

    def test_open_sheet_refreshes_on_presets_setstates_and_skips_active_drag(self):
        self.mock_ha_store.reset_states(all_on=True, brightness=180)
        context, page = self._open_map_page()
        try:
            # --- Light sheet: preset buttons update header & #barB ---
            page.evaluate('() => window.amap.core.openLightSheet("light.living_room_lr1")')
            tracking_light = page.evaluate(
                "() => ({ sheetE: window.amap.core.sheetE, sheetRoom: window.amap.core.sheetRoom })"
            )
            self.assertEqual(tracking_light["sheetE"], "light.living_room_lr1")
            self.assertIsNone(tracking_light["sheetRoom"])

            # Click "25%" preset
            page.locator('#sheet button[data-act="25"]').click()
            page.wait_for_function(
                '() => document.querySelector("#barB .pct").textContent === "25%"'
            )
            snap_25 = page.evaluate(
                """() => ({
                    hd: document.querySelector("#sheet .hd span").textContent,
                    width: document.querySelector("#barB .fill").style.width,
                    pct: document.querySelector("#barB .pct").textContent,
                })"""
            )
            self.assertIn("on 25%", snap_25["hd"])
            self.assertEqual(snap_25["width"], "25%")
            self.assertEqual(snap_25["pct"], "25%")

            # Click "Off" preset
            page.locator('#sheet button[data-act="off"]').click()
            page.wait_for_function(
                '() => document.querySelector("#barB .pct").textContent === "\\u2014"'
            )
            snap_off = page.evaluate(
                """() => ({
                    hd: document.querySelector("#sheet .hd span").textContent,
                    width: document.querySelector("#barB .fill").style.width,
                    pct: document.querySelector("#barB .pct").textContent,
                })"""
            )
            self.assertTrue(snap_off["hd"].endswith("off"))
            self.assertEqual(snap_off["width"], "0%")
            self.assertEqual(snap_off["pct"], "\u2014")

            # Click "100%" preset
            page.locator('#sheet button[data-act="100"]').click()
            page.wait_for_function(
                '() => document.querySelector("#barB .pct").textContent === "100%"'
            )

            # External setStates updates #barB, #barK, and HS (#barH/#barS) when not dragging
            ws_snap = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["light.living_room_lr1"].state = "on";
                    next["light.living_room_lr1"].attributes.brightness = 128;
                    next["light.living_room_lr1"].attributes.color_temp_kelvin = 4500;
                    next["light.living_room_lr1"].attributes.hs_color = [240, 80];
                    core.setStates(next);
                    return {
                        hd: document.querySelector("#sheet .hd span").textContent,
                        barBPct: document.querySelector("#barB .pct").textContent,
                        barBWidth: document.querySelector("#barB .fill").style.width,
                        barKPct: document.querySelector("#barK .pct").textContent,
                        barHPct: document.querySelector("#barH .pct").textContent,
                        barSPct: document.querySelector("#barS .pct").textContent,
                    };
                }"""
            )
            self.assertIn("on 50%", ws_snap["hd"])
            self.assertEqual(ws_snap["barBPct"], "50%")
            self.assertEqual(ws_snap["barBWidth"], "50%")
            self.assertEqual(ws_snap["barKPct"], "4500K")
            self.assertEqual(ws_snap["barHPct"], "240\u00b0")
            self.assertEqual(ws_snap["barSPct"], "80%")

            # Active drag guard: refreshSheet skips #barB while dragging
            drag_guard = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const bar = document.querySelector("#barB");
                    const r = bar.getBoundingClientRect();
                    bar.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, pointerId: 30, buttons: 1, clientX: r.left + r.width * 0.3
                    }));
                    // Simulate incoming state update at 90% while pointer is still down at 30%
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["light.living_room_lr1"].attributes.brightness = 230;
                    core.setStates(next);
                    const during = {
                        width: bar.querySelector(".fill").style.width,
                        pct: bar.querySelector(".pct").textContent,
                        hd: document.querySelector("#sheet .hd span").textContent,
                    };
                    bar.dispatchEvent(new PointerEvent("pointercancel", { bubbles: true, pointerId: 30 }));
                    core.refreshSheet();
                    const after = {
                        width: bar.querySelector(".fill").style.width,
                        pct: bar.querySelector(".pct").textContent,
                    };
                    return { during, after };
                }"""
            )
            self.assertEqual(drag_guard["during"]["width"], "30%")
            self.assertEqual(drag_guard["during"]["pct"], "30%")
            self.assertIn("on 90%", drag_guard["during"]["hd"])
            self.assertEqual(drag_guard["after"]["width"], "90%")
            self.assertEqual(drag_guard["after"]["pct"], "90%")

            # --- Room sheet: tracking, presets, and closeSheet ---
            page.evaluate('() => window.amap.core.openRoomSheet("kitchen")')
            tracking_room = page.evaluate(
                "() => ({ sheetE: window.amap.core.sheetE, sheetRoom: window.amap.core.sheetRoom })"
            )
            self.assertIsNone(tracking_room["sheetE"])
            self.assertEqual(tracking_room["sheetRoom"], "kitchen")

            # Click "All off" preset on Kitchen room sheet
            page.locator('#sheet button[data-act="off"]').click()
            page.wait_for_function(
                '() => document.querySelector("#sheet .hd span").textContent === "0/4 on"'
            )
            room_off = page.evaluate(
                """() => ({
                    hd: document.querySelector("#sheet .hd span").textContent,
                    width: document.querySelector("#barR .fill").style.width,
                    pct: document.querySelector("#pR").textContent,
                })"""
            )
            self.assertEqual(room_off["hd"], "0/4 on")
            self.assertEqual(room_off["width"], "0%")
            self.assertEqual(room_off["pct"], "\u2014")

            # Click "50%" preset on Kitchen room sheet
            page.locator('#sheet button[data-act="50"]').click()
            page.wait_for_function(
                '() => document.querySelector("#sheet .hd span").textContent === "4/4 on" && document.querySelector("#pR").textContent === "50%"'
            )
            room_50 = page.evaluate(
                """() => ({
                    hd: document.querySelector("#sheet .hd span").textContent,
                    width: document.querySelector("#barR .fill").style.width,
                    pct: document.querySelector("#pR").textContent,
                })"""
            )
            self.assertEqual(room_50["hd"], "4/4 on")
            self.assertEqual(room_50["width"], "50%")
            self.assertEqual(room_50["pct"], "50%")

            # closeSheet clears both sheetE and sheetRoom
            closed = page.evaluate(
                """() => {
                    window.amap.core.closeSheet();
                    return {
                        sheetE: window.amap.core.sheetE,
                        sheetRoom: window.amap.core.sheetRoom,
                        shown: document.querySelector("#sheet").classList.contains("show"),
                    };
                }"""
            )
            self.assertIsNone(closed["sheetE"])
            self.assertIsNone(closed["sheetRoom"])
            self.assertFalse(closed["shown"])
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
