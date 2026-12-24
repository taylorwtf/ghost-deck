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
    ("light.living_room_lr1", "Living 1"),
    ("light.living_room_lr2", "Living 2"),
    ("light.living_room_lr3", "Living 3"),
    ("light.living_room_hue_lightstrip_plus_1", "Strip"),
    ("light.kitchen_ki1", "Kitchen 1"),
    ("light.kitchen_ki2", "Kitchen 2"),
    ("light.kitchen_ki3", "Kitchen 3"),
    ("light.kitchen_ki4", "Kitchen 4"),
    ("light.office_office_1", "Office 1"),
    ("light.office_office_2", "Office 2"),
    ("light.office_office_3", "Office 3"),
    ("light.office_office_4", "Office 4"),
    ("light.bedroom_be1", "Bed 1"),
    ("light.bedroom_be2", "Bed 2"),
    ("light.bedroom_be3", "Bed 3"),
    ("light.bedroom_be4", "Bed 4"),
    ("light.hallway_hall", "Hall"),
]

KITCHEN_LIGHTS = {
    "light.kitchen_ki1",
    "light.kitchen_ki2",
    "light.kitchen_ki3",
    "light.kitchen_ki4",
}


class MockHAStateServer:
    """In-process mock Home Assistant REST API with strict brightness validation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset_states(all_on=True)

    def reset_states(self, all_on=True, kitchen_on=None):
        with self.lock:
            self.states = {}
            self.service_calls = []
            for eid, name in KNOWN_LIGHTS:
                is_on = all_on
                if kitchen_on is not None and eid in KITCHEN_LIGHTS:
                    is_on = kitchen_on
                attrs = {"friendly_name": name, "supported_color_modes": ["brightness"]}
                if is_on:
                    attrs["brightness"] = 180
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "on" if is_on else "off",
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
                    status = 200
                    if "brightness" in data:
                        b = data["brightness"]
                        if b is None or isinstance(b, bool) or not isinstance(b, (int, float)) or b < 1 or b > 255:
                            status = 400
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "path": self.path, "data": data, "status": status}
                        )
                        if status == 200 and data.get("entity_id") in store.states:
                            st = store.states[data["entity_id"]]
                            st["state"] = "on"
                            if "brightness" in data:
                                st["attributes"]["brightness"] = data["brightness"]
                    if status != 200:
                        self._send_json(400, {"message": "expected int for dictionary value @ data['brightness']"})
                    else:
                        self._send_json(200, [])
                    return

                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_off", "path": self.path, "data": data, "status": 200}
                        )
                        if data.get("entity_id") in store.states:
                            st = store.states[data["entity_id"]]
                            st["state"] = "off"
                            st["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return

                self._send_json(404, {"message": "Unknown service"})

        return Handler


class TestAmapRoomAllOnAndHeaderAllOff(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_test_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_AMAP\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-regression"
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

    def _open_map_page(self, wait_live=True):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
        page.wait_for_function("() => Boolean(window.amap && window.amap.core && window.amapIntent)")
        if wait_live:
            page.wait_for_function(
                "() => window.amap.bridge && window.amap.bridge.connected && Object.keys(window.amap.core.states).length >= 17"
            )
        return context, page

    def test_live_room_all_on_presets_and_off(self):
        self.mock_ha_store.reset_states(all_on=True, kitchen_on=False)
        context, page = self._open_map_page(wait_live=True)
        try:
            # Open Kitchen room sheet and click "All on"
            page.evaluate('() => window.amap.core.openRoomSheet("kitchen")')
            page.locator('#sheet button[data-act="on"]').click()

            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("Kitchen")'
            )
            toast_text = page.locator("#toast").text_content()
            self.assertEqual(toast_text, "Kitchen \u00b7 100% \u00b7 4 lamps")
            self.assertNotIn("NaN", toast_text)

            with self.mock_ha_store.lock:
                turn_on_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(turn_on_calls), 4)
            self.assertEqual({c["data"]["entity_id"] for c in turn_on_calls}, KITCHEN_LIGHTS)
            for call in turn_on_calls:
                self.assertEqual(call["status"], 200)
                self.assertEqual(call["data"]["brightness"], 255)

            # Room 25% preset still works
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.locator('#sheet button[data-act="25"]').click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("25%")'
            )
            self.assertEqual(page.locator("#toast").text_content(), "Kitchen \u00b7 25% \u00b7 4 lamps")
            with self.mock_ha_store.lock:
                calls_25 = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(calls_25), 4)
            self.assertTrue(all(c["status"] == 200 and c["data"]["brightness"] == 64 for c in calls_25))

            # Room All off still works
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.locator('#sheet button[data-act="off"]').click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("off")'
            )
            self.assertEqual(page.locator("#toast").text_content(), "Kitchen \u00b7 off \u00b7 4 lamps")
            with self.mock_ha_store.lock:
                calls_off = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_off"]
            self.assertEqual(len(calls_off), 4)
        finally:
            context.close()

    def test_offline_room_all_on_and_direct_edge_cases(self):
        self.mock_ha_store.reset_states(all_on=False)
        context, page = self._open_map_page(wait_live=True)
        try:
            # Disconnected bridge must NOT fabricate lamp states when room All on is tapped
            page.evaluate("() => { window.amap.bridge.connected = false; window.amap.bridge.lastError = 'Home Assistant offline (HTTP 502)'; }")
            page.evaluate('() => window.amap.core.openRoomSheet("kitchen")')
            page.locator('#sheet button[data-act="on"]').click()

            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("offline")'
            )
            self.assertIn("offline", page.locator("#toast").text_content().lower())

            kitchen_states_offline = page.evaluate(
                """() => ["light.kitchen_ki1","light.kitchen_ki2","light.kitchen_ki3","light.kitchen_ki4"].map((id) => {
                    const s = window.amap.core.states[id];
                    return { id, state: s.state, brightness: s.attributes.brightness };
                })"""
            )
            for st in kitchen_states_offline:
                self.assertEqual(st["state"], "off")
                self.assertIsNone(st["brightness"])

            # Reconnect and verify direct turnOn edge cases: non-finite values default to 100 (255), >100 clamps to 100, <=0 turns off
            page.evaluate("() => { window.amap.bridge.connected = true; window.amap.bridge.lastError = null; }")
            results = page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const id = "light.kitchen_ki1";
                    const out = {};
                    for (const [label, val] of [["nan", NaN], ["undef", undefined], ["null", null], ["inf", Infinity], ["ninf", -Infinity], ["over", 150]]) {
                        await core.call("turn_off", { entity_id: id });
                        await core.turnOn(id, val);
                        out[label] = { state: core.states[id].state, brightness: core.states[id].attributes.brightness };
                    }
                    await core.turnOn(id, 0);
                    out.zero = { state: core.states[id].state, brightness: core.states[id].attributes.brightness };
                    await core.turnOn(id, 50);
                    await core.turnOn(id, -10);
                    out.neg = { state: core.states[id].state, brightness: core.states[id].attributes.brightness };
                    await core.roomAction("kitchen", "on", NaN);
                    out.roomNaNToast = document.querySelector("#toast").textContent;
                    return out;
                }"""
            )
            for label in ("nan", "undef", "null", "inf", "ninf", "over"):
                self.assertEqual(results[label]["state"], "on", label)
                self.assertEqual(results[label]["brightness"], 255, label)
            self.assertEqual(results["zero"]["state"], "off")
            self.assertEqual(results["neg"]["state"], "off")
            self.assertEqual(results["roomNaNToast"], "Kitchen \u00b7 100% \u00b7 4 lamps")
        finally:
            context.close()

    def test_header_all_off_confirmation_and_intent(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            dialogs = []
            accept_next = {"value": False}

            def on_dialog(dialog):
                dialogs.append({"type": dialog.type, "message": dialog.message})
                if accept_next["value"]:
                    dialog.accept()
                else:
                    dialog.dismiss()

            page.on("dialog", on_dialog)

            # 1. Cancel confirmation -> no turn_off calls sent
            accept_next["value"] = False
            page.locator("#bAllOff").click()
            self.assertEqual(len(dialogs), 1)
            self.assertEqual(dialogs[0]["type"], "confirm")
            self.assertEqual(dialogs[0]["message"], "Turn off all 17 mapped lamps?")
            with self.mock_ha_store.lock:
                self.assertEqual(len(self.mock_ha_store.service_calls), 0)

            # 2. Accept confirmation -> turns off all 17 lamps
            accept_next["value"] = True
            page.locator("#bAllOff").click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("all off")'
            )
            self.assertEqual(len(dialogs), 2)
            self.assertEqual(page.locator("#toast").text_content(), "all off \u00b7 17 lamps")
            with self.mock_ha_store.lock:
                off_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_off"]
            self.assertEqual(len(off_calls), 17)

            # 3. Already off -> skips confirm dialog and shows existing toast
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.locator("#bAllOff").click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("already off")'
            )
            self.assertEqual(len(dialogs), 2, "confirm dialog should not appear when all lamps are already off")
            self.assertEqual(
                page.locator("#toast").text_content(),
                "every reachable mapped lamp is already off",
            )
            with self.mock_ha_store.lock:
                self.assertEqual(len(self.mock_ha_store.service_calls), 0)

            # 4. Programmatic window.amapIntent.allOff() does not prompt confirm
            page.evaluate('() => window.amap.core.roomAction("kitchen", "on", 100)')
            page.wait_for_function(
                '() => window.amap.core.isOn("light.kitchen_ki1")'
            )
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.evaluate("() => window.amapIntent.allOff()")
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("all off")'
            )
            self.assertEqual(len(dialogs), 2, "amapIntent.allOff() must not block on confirm()")
            with self.mock_ha_store.lock:
                intent_off = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_off"]
            self.assertEqual(len(intent_off), 4)
        finally:
            context.close()

    def test_unreachable_on_lights_excluded_from_room_and_tray_lit_state(self):
        self.mock_ha_store.reset_states(all_on=False)
        with self.mock_ha_store.lock:
            # Hallway: sole light is state "on" but reachable: false
            hall = self.mock_ha_store.states["light.hallway_hall"]
            hall["state"] = "on"
            hall["attributes"]["brightness"] = 255
            hall["attributes"]["reachable"] = False

            # Kitchen: mixed room — 1 reachable on (40%), 1 unreachable on (100%), 2 off
            ki1 = self.mock_ha_store.states["light.kitchen_ki1"]
            ki1["state"] = "on"
            ki1["attributes"]["brightness"] = 102
            ki1["attributes"]["reachable"] = True

            ki2 = self.mock_ha_store.states["light.kitchen_ki2"]
            ki2["state"] = "on"
            ki2["attributes"]["brightness"] = 255
            ki2["attributes"]["reachable"] = False

        context, page = self._open_map_page(wait_live=True)
        try:
            state = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const hallEls = core._roomEls.hallway;
                    const kitEls = core._roomEls.kitchen;
                    const trayHeaders = Array.from(document.querySelectorAll("#tray h2")).map((h) => h.textContent);
                    const intentLights = window.amapIntent.lights();
                    const intentHall = intentLights.find((x) => x.e === "light.hallway_hall");
                    return {
                        hallIsOn: core.isOn("light.hallway_hall"),
                        hallUnreach: core.unreachable("light.hallway_hall"),
                        hallIsLit: core.isLit("light.hallway_hall"),
                        hallBlend: core.roomBlend("hallway"),
                        hallPolyClass: hallEls.poly.getAttribute("class"),
                        hallGiDisplay: hallEls.gi.getAttribute("display"),
                        hallLabClass: hallEls.lab.getAttribute("class"),
                        hallStatClass: hallEls.stat.getAttribute("class"),
                        hallStatText: hallEls.stat.textContent,
                        kit1IsLit: core.isLit("light.kitchen_ki1"),
                        kit2IsLit: core.isLit("light.kitchen_ki2"),
                        kitPolyClass: kitEls.poly.getAttribute("class"),
                        kitGiDisplay: kitEls.gi.getAttribute("display"),
                        kitStatText: kitEls.stat.textContent,
                        trayHeaders,
                        intentHall,
                    };
                }"""
            )

            # Hallway (all lights unreachable on)
            self.assertTrue(state["hallIsOn"])
            self.assertTrue(state["hallUnreach"])
            self.assertFalse(state["hallIsLit"])
            self.assertIsNone(state["hallBlend"])
            self.assertEqual(state["hallPolyClass"], "room")
            self.assertEqual(state["hallGiDisplay"], "none")
            self.assertEqual(state["hallLabClass"], "roomlab")
            self.assertEqual(state["hallStatClass"], "roomstat")
            self.assertEqual(state["hallStatText"], "1 no link")
            self.assertIn("Hallway \u00b7 0/1", state["trayHeaders"])
            # window.amapIntent.lights() keeps raw on/unreachable separately
            self.assertTrue(state["intentHall"]["on"])
            self.assertTrue(state["intentHall"]["unreachable"])

            # Kitchen (mixed: 1 reachable on @ 40%, 1 unreachable on @ 100%, 2 off)
            self.assertTrue(state["kit1IsLit"])
            self.assertFalse(state["kit2IsLit"])
            self.assertEqual(state["kitPolyClass"], "room lit")
            self.assertIsNone(state["kitGiDisplay"])
            self.assertEqual(state["kitStatText"], "1/4 \u00b7 40%")
            self.assertIn("Kitchen \u00b7 1/4", state["trayHeaders"])

            # Room sheet for Hallway: 0/1 on, 0% bar
            hall_sheet = page.evaluate(
                """() => {
                    window.amap.core.openRoomSheet("hallway");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barR .fill").style.width,
                        pct: document.querySelector("#pR").textContent,
                    };
                }"""
            )
            self.assertEqual(hall_sheet["span"], "0/1 on")
            self.assertEqual(hall_sheet["fillWidth"], "0%")
            self.assertEqual(hall_sheet["pct"], "\u2014")

            # Room sheet for Kitchen: 1/4 on, 40% bar (excludes unreachable 100% light)
            kit_sheet = page.evaluate(
                """() => {
                    window.amap.core.openRoomSheet("kitchen");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barR .fill").style.width,
                        pct: document.querySelector("#pR").textContent,
                    };
                }"""
            )
            self.assertEqual(kit_sheet["span"], "1/4 on")
            self.assertEqual(kit_sheet["fillWidth"], "40%")
            self.assertEqual(kit_sheet["pct"], "40%")

            # Edit-mode tray swatches exclude unreachable on lights
            edit_swatches = page.evaluate(
                """() => {
                    window.amap.core.setEdit(true);
                    const cls = (id) => document.querySelector('#tray .item[data-light="' + id + '"] .sw').className;
                    return {
                        hall: cls("light.hallway_hall"),
                        ki1: cls("light.kitchen_ki1"),
                        ki2: cls("light.kitchen_ki2"),
                    };
                }"""
            )
            self.assertEqual(edit_swatches["hall"], "sw")
            self.assertEqual(edit_swatches["ki1"], "sw on")
            self.assertEqual(edit_swatches["ki2"], "sw")
        finally:
            context.close()

    def test_light_sheet_and_colour_class_gated_on_reachability(self):
        self.mock_ha_store.reset_states(all_on=False)
        with self.mock_ha_store.lock:
            # Unreachable "on" lamp with colour + kelvin capabilities
            hall = self.mock_ha_store.states["light.hallway_hall"]
            hall["state"] = "on"
            hall["attributes"].update(
                {
                    "brightness": 255,
                    "reachable": False,
                    "supported_color_modes": ["color_temp", "hs"],
                    "hs_color": [30, 80],
                    "color_temp_kelvin": 3200,
                }
            )

            # Reachable "on" lamp with colour + kelvin capabilities
            ki1 = self.mock_ha_store.states["light.kitchen_ki1"]
            ki1["state"] = "on"
            ki1["attributes"].update(
                {
                    "brightness": 102,
                    "reachable": True,
                    "supported_color_modes": ["color_temp", "hs"],
                    "hs_color": [210, 60],
                    "color_temp_kelvin": 3500,
                }
            )

            # "unavailable" lamp with colour + kelvin capabilities
            ki2 = self.mock_ha_store.states["light.kitchen_ki2"]
            ki2["state"] = "unavailable"
            ki2["attributes"].update(
                {
                    "supported_color_modes": ["color_temp", "hs"],
                    "hs_color": [120, 70],
                    "color_temp_kelvin": 4000,
                }
            )

            # "unknown" lamp
            ki3 = self.mock_ha_store.states["light.kitchen_ki3"]
            ki3["state"] = "unknown"

            # Reachable "off" lamp
            ki4 = self.mock_ha_store.states["light.kitchen_ki4"]
            ki4["state"] = "off"
            ki4["attributes"]["reachable"] = True

        context, page = self._open_map_page(wait_live=True)
        try:
            lamp_classes = page.evaluate(
                """() => {
                    const cls = (id) => {
                        const g = document.querySelector('#gLamps g.lamp[data-light="' + id + '"]');
                        return g ? g.getAttribute("class").split(/\\s+/) : [];
                    };
                    return {
                        hall: cls("light.hallway_hall"),
                        ki1: cls("light.kitchen_ki1"),
                        ki2: cls("light.kitchen_ki2"),
                    };
                }"""
            )
            self.assertIn("unreach", lamp_classes["hall"])
            self.assertNotIn("lit", lamp_classes["hall"])
            self.assertNotIn("colour", lamp_classes["hall"])

            self.assertIn("lit", lamp_classes["ki1"])
            self.assertIn("colour", lamp_classes["ki1"])
            self.assertNotIn("unreach", lamp_classes["ki1"])

            self.assertIn("unreach", lamp_classes["ki2"])
            self.assertNotIn("lit", lamp_classes["ki2"])
            self.assertNotIn("colour", lamp_classes["ki2"])

            def wait_sheet_settled():
                page.wait_for_function(
                    """() => {
                        const s = document.querySelector("#sheet");
                        if (!s || !s.classList.contains("show")) return false;
                        const tf = getComputedStyle(s).transform;
                        return tf === "none" || tf === "matrix(1, 0, 0, 1, 0, 0)";
                    }"""
                )

            def drag_bar_k(frac):
                wait_sheet_settled()
                box = page.locator("#barK").bounding_box()
                self.assertIsNotNone(box)
                x0 = box["x"] + box["width"] * 0.25
                x1 = box["x"] + box["width"] * frac
                y = box["y"] + box["height"] * 0.5
                page.mouse.move(x0, y)
                page.mouse.down()
                page.mouse.move(x1, y, steps=4)
                page.mouse.up()
                page.wait_for_timeout(150)

            # 1. Unreachable "on" lamp sheet
            hall_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.hallway_hall");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                        sheetKBefore: window.amap.core.sheetK,
                    };
                }"""
            )
            self.assertEqual(hall_sheet["span"], "Hallway \u00b7 no link")
            self.assertEqual(hall_sheet["fillWidth"], "0%")
            self.assertEqual(hall_sheet["pct"], "\u2014")

            drag_bar_k(0.8)
            hall_k_after = page.evaluate("() => window.amap.core.sheetK")
            self.assertNotEqual(hall_k_after, hall_sheet["sheetKBefore"])
            with self.mock_ha_store.lock:
                turn_on_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(turn_on_calls), 0, "#barK drag on unreachable 'on' lamp must not call turn_on")

            # Explicit On button remains functional for retrying a recovering lamp
            page.locator('#sheet button[data-act="on"]').click()
            page.wait_for_timeout(150)
            with self.mock_ha_store.lock:
                retry_calls = [
                    c for c in self.mock_ha_store.service_calls
                    if c["service"] == "turn_on" and c["data"].get("entity_id") == "light.hallway_hall"
                ]
                self.mock_ha_store.service_calls.clear()
            self.assertEqual(len(retry_calls), 1, "Explicit On button should still dispatch turn_on")

            # 2. "unavailable" lamp sheet
            ki2_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.kitchen_ki2");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                        sheetKBefore: window.amap.core.sheetK,
                    };
                }"""
            )
            self.assertEqual(ki2_sheet["span"], "Kitchen \u00b7 no link")
            self.assertEqual(ki2_sheet["fillWidth"], "0%")
            self.assertEqual(ki2_sheet["pct"], "\u2014")

            drag_bar_k(0.75)
            ki2_k_after = page.evaluate("() => window.amap.core.sheetK")
            self.assertNotEqual(ki2_k_after, ki2_sheet["sheetKBefore"])
            with self.mock_ha_store.lock:
                turn_on_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(turn_on_calls), 0, "#barK drag on unavailable lamp must not call turn_on")

            # 3. "unknown" lamp sheet
            ki3_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.kitchen_ki3");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                    };
                }"""
            )
            self.assertEqual(ki3_sheet["span"], "Kitchen \u00b7 no link")
            self.assertEqual(ki3_sheet["fillWidth"], "0%")
            self.assertEqual(ki3_sheet["pct"], "\u2014")

            # 4. Reachable "on" lamp sheet keeps live brightness & kelvin updates
            ki1_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.kitchen_ki1");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                    };
                }"""
            )
            self.assertEqual(ki1_sheet["span"], "Kitchen \u00b7 on 40%")
            self.assertEqual(ki1_sheet["fillWidth"], "40%")
            self.assertEqual(ki1_sheet["pct"], "40%")

            drag_bar_k(0.7)
            with self.mock_ha_store.lock:
                ki1_kelvin_calls = [
                    c for c in self.mock_ha_store.service_calls
                    if c["service"] == "turn_on"
                    and c["data"].get("entity_id") == "light.kitchen_ki1"
                    and "kelvin" in c["data"]
                ]
            self.assertGreaterEqual(len(ki1_kelvin_calls), 1, "#barK drag on reachable 'on' lamp must send kelvin")

            # 5. Reachable "off" lamp sheet
            ki4_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.kitchen_ki4");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                    };
                }"""
            )
            self.assertEqual(ki4_sheet["span"], "Kitchen \u00b7 off")
            self.assertEqual(ki4_sheet["fillWidth"], "0%")
            self.assertEqual(ki4_sheet["pct"], "\u2014")
        finally:
            context.close()

    def test_chrome56_syntax_compatibility(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        # Verify valid JS syntax via node --check
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

        # Strip single-line comments, block comments, and string/template literals roughly enough to catch ?. and ??
        # Use a simple state-machine scanner in Python to ignore strings and comments accurately.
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
