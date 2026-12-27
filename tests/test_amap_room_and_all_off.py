import copy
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

    def reset_states(self, all_on=True, kitchen_on=None, extra_entities=None):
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
            if extra_entities:
                for ent in extra_entities:
                    self.states[ent["entity_id"]] = copy.deepcopy(ent)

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
                    err_msg = None
                    if "brightness" in data:
                        b = data["brightness"]
                        if b is None or isinstance(b, bool) or not isinstance(b, (int, float)) or b < 1 or b > 255:
                            status = 400
                            err_msg = "expected int for dictionary value @ data['brightness']"
                    if status == 200 and "kelvin" in data and "hs_color" in data:
                        status = 400
                        err_msg = "two or more values in the same group of exclusion 'Color descriptors'"
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "domain": "light", "path": self.path, "data": data, "status": status}
                        )
                        if status == 200 and data.get("entity_id") in store.states:
                            st = store.states[data["entity_id"]]
                            st["state"] = "on"
                            if "brightness" in data:
                                st["attributes"]["brightness"] = data["brightness"]
                            if "kelvin" in data:
                                st["attributes"]["color_temp_kelvin"] = data["kelvin"]
                                st["attributes"].pop("hs_color", None)
                            if "hs_color" in data:
                                st["attributes"]["hs_color"] = data["hs_color"]
                                st["attributes"].pop("color_temp_kelvin", None)
                    if status != 200:
                        self._send_json(400, {"message": err_msg})
                    else:
                        self._send_json(200, [])
                    return

                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_off", "domain": "light", "path": self.path, "data": data, "status": 200}
                        )
                        if data.get("entity_id") in store.states:
                            st = store.states[data["entity_id"]]
                            st["state"] = "off"
                            st["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return

                if self.path == "/api/services/switch/turn_on":
                    status = 200
                    err_msg = None
                    forbidden = [k for k in ("brightness", "transition", "kelvin", "hs_color") if k in data]
                    if forbidden:
                        status = 400
                        err_msg = f"extra keys not allowed @ data[{forbidden[0]!r}]"
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "domain": "switch", "path": self.path, "data": data, "status": status}
                        )
                        if status == 200 and data.get("entity_id") in store.states:
                            store.states[data["entity_id"]]["state"] = "on"
                    if status != 200:
                        self._send_json(400, {"message": err_msg})
                    else:
                        self._send_json(200, [])
                    return

                if self.path == "/api/services/switch/turn_off":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_off", "domain": "switch", "path": self.path, "data": data, "status": 200}
                        )
                        if data.get("entity_id") in store.states:
                            store.states[data["entity_id"]]["state"] = "off"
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

    def _drag_bar(self, page, selector, frac):
        loc = page.locator(selector)
        loc.wait_for(state="visible")
        loc.hover()
        box = loc.bounding_box()
        self.assertIsNotNone(box, f"Missing bounding box for {selector}")
        y = box["y"] + box["height"] / 2.0
        x_start = box["x"] + max(2.0, box["width"] * max(0.05, frac - 0.1))
        x_end = box["x"] + box["width"] * frac
        page.mouse.move(x_start, y)
        page.mouse.down()
        page.mouse.move(x_end, y)
        page.mouse.up()

    def test_switch_turn_on_omits_light_fields_in_default_and_transition_modes(self):
        sw_id = "switch.kitchen_kettle"
        self.mock_ha_store.reset_states(
            all_on=False,
            extra_entities=[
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
        context, page = self._open_map_page(wait_live=True)
        try:
            page.wait_for_function(
                f'() => Boolean(window.amap.core.states["{sw_id}"]) && window.amap.core.L.lights.some((l) => l.e === "{sw_id}")'
            )

            for bmode in ("instant", "transition"):
                if bmode == "transition":
                    page.evaluate('() => localStorage.setItem("amap_bmode", "transition")')
                else:
                    page.evaluate('() => localStorage.removeItem("amap_bmode")')

                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()

                # 1. toggle() from off -> switch/turn_on
                page.evaluate(f'async () => {{ await window.amap.core.call("turn_off", {{ entity_id: "{sw_id}" }}); await window.amap.core.toggle("{sw_id}"); }}')

                # 2. roomAction("kitchen", "on", 75) -> includes switch.kitchen_kettle and kitchen lights
                page.evaluate('async () => { await window.amap.core.roomAction("kitchen", "on", 75); }')

                # 3. runScene() -> includes switch.kitchen_kettle
                page.evaluate('async () => { await window.amap.core.runScene({ name: "KettleTest", rooms: { kitchen: 60 } }); }')

                # 4. endRing() -> turns on switch.kitchen_kettle
                page.evaluate(f'() => {{ window.amap.core.ringOn = true; window.amap.core.ringPct = 80; window.amap.core.endRing("{sw_id}"); }}')
                page.wait_for_timeout(150)

                # 5. Light sheet controls on switch.*: #barB and percentage presets are hidden; On/Off/Close remain
                page.evaluate(f'() => window.amap.core.openLightSheet("{sw_id}")')
                self.assertEqual(page.locator("#barB").count(), 0, "switch.* sheet must omit #barB")
                for pct_act in ("25", "50", "100"):
                    self.assertEqual(
                        page.locator(f'#sheet button[data-act="{pct_act}"]').count(),
                        0,
                        f"switch.* sheet must omit {pct_act}% button",
                    )
                page.locator('#sheet button[data-act="on"]').click()
                page.wait_for_timeout(120)
                sw_header = page.locator("#sheet .hd span").text_content()
                self.assertEqual(sw_header, "Kitchen \u00b7 on", "Non-dimmable lit switch header must show 'on' without '100%'")

                # 6. Zero percentage still calls switch/turn_off
                page.evaluate(f'async () => {{ await window.amap.core.turnOn("{sw_id}", 0); }}')

                with self.mock_ha_store.lock:
                    calls = list(self.mock_ha_store.service_calls)

                sw_on = [c for c in calls if c["path"] == "/api/services/switch/turn_on"]
                sw_off = [c for c in calls if c["path"] == "/api/services/switch/turn_off"]
                light_on = [c for c in calls if c["path"] == "/api/services/light/turn_on"]

                self.assertGreaterEqual(len(sw_on), 5, f"Expected switch/turn_on calls in {bmode} mode, got {len(sw_on)}")
                for c in sw_on:
                    self.assertEqual(c["status"], 200, f"switch/turn_on rejected in {bmode}: {c}")
                    self.assertEqual(c["data"], {"entity_id": sw_id}, f"Unexpected keys in switch/turn_on ({bmode}): {c['data']}")

                self.assertGreaterEqual(len(sw_off), 2, f"Expected switch/turn_off calls in {bmode} mode")
                for c in sw_off:
                    self.assertEqual(c["status"], 200)
                    self.assertEqual(c["data"], {"entity_id": sw_id})

                # Verify light.* still gets brightness and optional transition in transition mode
                self.assertGreater(len(light_on), 0)
                for c in light_on:
                    self.assertEqual(c["status"], 200)
                    self.assertIn("brightness", c["data"])
                    if bmode == "transition":
                        self.assertEqual(c["data"].get("transition"), 0.4)
                    else:
                        self.assertNotIn("transition", c["data"])
        finally:
            context.close()

    def test_dual_mode_rgb_cct_lights_never_combine_kelvin_and_hs_color(self):
        hs_eid = "light.living_room_lr1"
        xy_eid = "light.living_room_lr2"
        self.mock_ha_store.reset_states(all_on=False)
        with self.mock_ha_store.lock:
            # Dual-mode RGB+CCT (color_temp + hs), initially OFF with no color attrs
            self.mock_ha_store.states[hs_eid]["attributes"] = {
                "friendly_name": "Living 1 RGB+CCT",
                "supported_color_modes": ["color_temp", "hs"],
            }
            # Dual-mode RGB+CCT (color_temp + xy), initially ON reporting BOTH color_temp_kelvin and derived hs_color
            self.mock_ha_store.states[xy_eid]["state"] = "on"
            self.mock_ha_store.states[xy_eid]["attributes"] = {
                "friendly_name": "Living 2 XY+CCT",
                "supported_color_modes": ["color_temp", "xy"],
                "brightness": 180,
                "color_temp_kelvin": 3500,
                "hs_color": [30, 50],
            }

        context, page = self._open_map_page(wait_live=True)
        try:
            # --- Case A: Off dual-mode light with neither kelvin nor hs_color -> sheetMode is null ---
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.evaluate(f'() => window.amap.core.openLightSheet("{hs_eid}")')
            self.assertIsNone(page.evaluate("() => window.amap.core.sheetMode"))

            # Drag #barB and tap On / 25% / 50% / 100% -> brightness only, no kelvin, no hs_color
            self._drag_bar(page, "#barB", 0.5)
            page.wait_for_timeout(120)
            for act in ("on", "25", "50", "100"):
                page.locator(f'#sheet button[data-act="{act}"]').click()
                page.wait_for_timeout(80)

            with self.mock_ha_store.lock:
                off_seed_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
            self.assertGreaterEqual(len(off_seed_calls), 5)
            for c in off_seed_calls:
                self.assertEqual(c["status"], 200)
                self.assertIn("brightness", c["data"])
                self.assertNotIn("kelvin", c["data"])
                self.assertNotIn("hs_color", c["data"])

            # --- Case B: Both (color_temp + hs) and (color_temp + xy) full workflows ---
            for eid in (hs_eid, xy_eid):
                # Re-open sheet
                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                page.evaluate(f'() => window.amap.core.openLightSheet("{eid}")')

                # Initial #barB drag must never combine kelvin and hs_color
                self._drag_bar(page, "#barB", 0.6)
                page.wait_for_timeout(120)
                with self.mock_ha_store.lock:
                    init_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
                self.assertGreaterEqual(len(init_calls), 1)
                for c in init_calls:
                    self.assertEqual(c["status"], 200)
                    self.assertFalse("kelvin" in c["data"] and "hs_color" in c["data"], f"Combined modes: {c['data']}")

                # #barK drag -> sheetMode becomes "kelvin", followed by #barB and presets -> kelvin only
                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                self._drag_bar(page, "#barK", 0.4)
                page.wait_for_timeout(120)
                self.assertEqual(page.evaluate("() => window.amap.core.sheetMode"), "kelvin")

                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                self._drag_bar(page, "#barB", 0.7)
                page.wait_for_timeout(120)
                for act in ("on", "25", "50", "100"):
                    page.locator(f'#sheet button[data-act="{act}"]').click()
                    page.wait_for_timeout(80)

                with self.mock_ha_store.lock:
                    kelvin_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
                self.assertGreaterEqual(len(kelvin_calls), 5)
                for c in kelvin_calls:
                    self.assertEqual(c["status"], 200)
                    self.assertIn("kelvin", c["data"])
                    self.assertNotIn("hs_color", c["data"])

                # pickHs() -> sheetMode becomes "hs", followed by #barB and presets -> hs_color only
                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                page.evaluate(f'async () => {{ await window.amap.core.pickHs("{eid}", 210, 85); }}')
                self.assertEqual(page.evaluate("() => window.amap.core.sheetMode"), "hs")

                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                self._drag_bar(page, "#barB", 0.8)
                page.wait_for_timeout(120)
                for act in ("on", "25", "50", "100"):
                    page.locator(f'#sheet button[data-act="{act}"]').click()
                    page.wait_for_timeout(80)

                with self.mock_ha_store.lock:
                    hs_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
                self.assertGreaterEqual(len(hs_calls), 5)
                for c in hs_calls:
                    self.assertEqual(c["status"], 200)
                    self.assertIn("hs_color", c["data"])
                    self.assertNotIn("kelvin", c["data"])

                # Direct turnOn() calls passing both kelvinV and colorV
                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                page.evaluate(
                    f"""async () => {{
                        const core = window.amap.core;
                        await core.turnOn("{eid}", 80, 3200, [120, 80]);
                        await core.turnOn("{eid}", 70, NaN, [120, 80]);
                        await core.turnOn("{eid}", 60, 0, [240, 90]);
                        await core.turnOn("{eid}", 50, -500, [60, 40]);
                    }}"""
                )
                with self.mock_ha_store.lock:
                    direct_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
                self.assertEqual(len(direct_calls), 4)
                for c in direct_calls:
                    self.assertEqual(c["status"], 200)
                    self.assertFalse("kelvin" in c["data"] and "hs_color" in c["data"])
                # First call had finite positive kelvin -> kelvin wins, no hs_color
                self.assertEqual(direct_calls[0]["data"].get("kelvin"), 3200)
                self.assertNotIn("hs_color", direct_calls[0]["data"])
                # Remaining 3 calls had invalid/non-positive kelvin -> hs_color used, no kelvin
                self.assertEqual(direct_calls[1]["data"].get("hs_color"), [120, 80])
                self.assertNotIn("kelvin", direct_calls[1]["data"])
                self.assertEqual(direct_calls[2]["data"].get("hs_color"), [240, 90])
                self.assertNotIn("kelvin", direct_calls[2]["data"])
                self.assertEqual(direct_calls[3]["data"].get("hs_color"), [60, 40])
                self.assertNotIn("kelvin", direct_calls[3]["data"])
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

            # 1. Unreachable "on" lamp sheet: controls are disabled and send zero calls; Close stays active
            hall_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.hallway_hall");
                    const acts = Array.from(document.querySelectorAll("#sheet button[data-act]")).map((b) => ({
                        act: b.dataset.act,
                        disabled: b.disabled,
                        ariaDisabled: b.getAttribute("aria-disabled"),
                        hasCls: b.classList.contains("is-disabled"),
                    }));
                    const bars = Array.from(document.querySelectorAll("#sheet .bar")).map((el) => ({
                        id: el.id,
                        ariaDisabled: el.getAttribute("aria-disabled"),
                        hasCls: el.classList.contains("is-disabled"),
                    }));
                    const swatchesDisabled = Array.from(document.querySelectorAll("#sheet .swatch")).every(
                        (el) => el.getAttribute("aria-disabled") === "true" && el.classList.contains("is-disabled")
                    );
                    const startChipsDisabled = Array.from(document.querySelectorAll("#sheet .achip"))
                        .filter((el) => el.dataset.anim !== "stop")
                        .every((el) => el.getAttribute("aria-disabled") === "true" && el.classList.contains("is-disabled"));
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                        sheetKBefore: window.amap.core.sheetK,
                        sheetHBefore: window.amap.core.sheetH,
                        sheetSBefore: window.amap.core.sheetS,
                        acts,
                        bars,
                        swatchesDisabled,
                        startChipsDisabled,
                    };
                }"""
            )
            self.assertEqual(hall_sheet["span"], "Hallway \u00b7 no link")
            self.assertEqual(hall_sheet["fillWidth"], "0%")
            self.assertEqual(hall_sheet["pct"], "\u2014")
            for btn in hall_sheet["acts"]:
                if btn["act"] == "close":
                    self.assertFalse(btn["disabled"], "Close button must stay enabled on unreachable sheet")
                    self.assertIsNone(btn["ariaDisabled"])
                    self.assertFalse(btn["hasCls"])
                else:
                    self.assertTrue(btn["disabled"], f"Button {btn['act']} must be disabled on unreachable sheet")
                    self.assertEqual(btn["ariaDisabled"], "true")
                    self.assertTrue(btn["hasCls"])
            self.assertGreaterEqual(len(hall_sheet["bars"]), 4)
            for bar in hall_sheet["bars"]:
                self.assertEqual(bar["ariaDisabled"], "true", f"Bar {bar['id']} must have aria-disabled=true")
                self.assertTrue(bar["hasCls"], f"Bar {bar['id']} must have is-disabled class")
            self.assertTrue(hall_sheet["swatchesDisabled"], "Swatches must be disabled on unreachable sheet")
            self.assertTrue(hall_sheet["startChipsDisabled"], "Animation start chips must be disabled on unreachable sheet")

            drag_bar_k(0.8)
            self._drag_bar(page, "#barB", 0.7)
            self._drag_bar(page, "#barH", 0.6)
            self._drag_bar(page, "#barS", 0.5)
            page.locator("#sheet .swatch").first.click()
            page.locator('#sheet .achip:not(.stop)').first.click()
            # Even forced invocation of disabled button onclick must not dispatch HA calls
            page.evaluate(
                """() => {
                    const btn = document.querySelector('#sheet button[data-act="on"]');
                    if (btn && btn.onclick) btn.onclick();
                }"""
            )
            page.wait_for_timeout(150)
            hall_after = page.evaluate(
                "() => ({ k: window.amap.core.sheetK, h: window.amap.core.sheetH, s: window.amap.core.sheetS })"
            )
            self.assertEqual(hall_after["k"], hall_sheet["sheetKBefore"])
            self.assertEqual(hall_after["h"], hall_sheet["sheetHBefore"])
            self.assertEqual(hall_after["s"], hall_sheet["sheetSBefore"])
            with self.mock_ha_store.lock:
                hall_calls = list(self.mock_ha_store.service_calls)
            self.assertEqual(len(hall_calls), 0, "Unreachable light sheet controls must send zero HA calls")

            # Close button remains clickable and closes the sheet
            page.locator('#sheet button[data-act="close"]').click()
            page.wait_for_timeout(100)
            self.assertFalse(page.evaluate('() => document.querySelector("#sheet").classList.contains("show")'))

            # 2. "unavailable" lamp sheet
            ki2_sheet = page.evaluate(
                """() => {
                    window.amap.core.openLightSheet("light.kitchen_ki2");
                    return {
                        span: document.querySelector("#sheet .hd span").textContent,
                        fillWidth: document.querySelector("#barB .fill").style.width,
                        pct: document.querySelector("#barB .pct").textContent,
                        sheetKBefore: window.amap.core.sheetK,
                        onDisabled: document.querySelector('#sheet button[data-act="on"]').disabled,
                    };
                }"""
            )
            self.assertEqual(ki2_sheet["span"], "Kitchen \u00b7 no link")
            self.assertEqual(ki2_sheet["fillWidth"], "0%")
            self.assertEqual(ki2_sheet["pct"], "\u2014")
            self.assertTrue(ki2_sheet["onDisabled"])

            drag_bar_k(0.75)
            ki2_k_after = page.evaluate("() => window.amap.core.sheetK")
            self.assertEqual(ki2_k_after, ki2_sheet["sheetKBefore"])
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

    def test_keydown_shortcuts_guarded_in_editable_fields_and_dialogs(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            # Enter edit mode and add a room (which selects it and pushes an undo entry)
            page.locator("#bEdit").click()
            page.wait_for_function("() => window.amap.core.EDIT === true")
            initial_count = page.evaluate("() => window.amap.core.L.rooms.length")

            page.locator("#addRoom").click()
            page.wait_for_function(
                f"() => window.amap.core.L.rooms.length === {initial_count + 1} && Boolean(window.amap.core.selected)"
            )
            added_id = page.evaluate("() => window.amap.core.selected")
            undo_depth = page.evaluate("() => window.amap.core.undoStack.length")
            self.assertGreaterEqual(undo_depth, 1)

            # 1. Focus the newly added room's name <input> inside #tray
            room_input = page.locator("#tray .item input").last
            room_input.click()
            room_input.press("End")
            room_input.press("Backspace")
            room_input.press("Delete")
            room_input.press("Control+z")
            room_input.press("Escape")

            state_after_tray_input = page.evaluate(
                """() => ({
                    edit: window.amap.core.EDIT,
                    selected: window.amap.core.selected,
                    roomCount: window.amap.core.L.rooms.length,
                    undoDepth: window.amap.core.undoStack.length,
                })"""
            )
            self.assertTrue(state_after_tray_input["edit"], "Escape inside #tray input must not exit edit mode")
            self.assertEqual(state_after_tray_input["selected"], added_id, "Backspace/Delete inside #tray input must not clear selection")
            self.assertEqual(state_after_tray_input["roomCount"], initial_count + 1, "Backspace/Delete inside #tray input must not delete selected room")
            self.assertEqual(state_after_tray_input["undoDepth"], undo_depth, "Ctrl+Z inside #tray input must not trigger map undo")

            # 2. Open #dlgImport, type shortcuts inside #jsonIn textarea, then Escape from #closeImport button
            page.locator("#imp").click()
            page.wait_for_selector("#dlgImport[open]")
            json_in = page.locator("#jsonIn")
            json_in.click()
            json_in.type("abc")
            json_in.press("Backspace")
            json_in.press("Delete")
            json_in.press("Control+z")
            self.assertEqual(page.evaluate("() => window.amap.core.L.rooms.length"), initial_count + 1)
            self.assertEqual(page.evaluate("() => window.amap.core.undoStack.length"), undo_depth)
            self.assertTrue(page.evaluate("() => window.amap.core.EDIT"))

            # Focus non-editable button inside #dlgImport and press Escape -> dialog closes, edit mode stays active
            page.locator("#closeImport").focus()
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#dlgImport').open")
            self.assertTrue(page.evaluate("() => window.amap.core.EDIT"), "Escape in #dlgImport must not exit edit mode")
            self.assertEqual(page.evaluate("() => window.amap.core.L.rooms.length"), initial_count + 1)

            # 3. Open #dlgSettings, test shortcuts in #origin input and Escape on #closeSettings button
            page.locator("#bGear").click()
            page.wait_for_selector("#dlgSettings[open]")
            origin_in = page.locator("#origin")
            origin_in.click()
            origin_in.type("http://test")
            origin_in.press("Backspace")
            origin_in.press("Delete")
            origin_in.press("Control+z")
            self.assertEqual(page.evaluate("() => window.amap.core.L.rooms.length"), initial_count + 1)
            self.assertEqual(page.evaluate("() => window.amap.core.undoStack.length"), undo_depth)
            self.assertTrue(page.evaluate("() => window.amap.core.EDIT"))

            page.locator("#closeSettings").focus()
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#dlgSettings').open")
            self.assertTrue(page.evaluate("() => window.amap.core.EDIT"), "Escape in #dlgSettings must not exit edit mode")

            # 4. Contenteditable element and synthetic events without ev.key / activeElement do not trigger shortcuts or throw
            ce_and_synth = page.evaluate(
                """() => {
                    const ce = document.createElement("div");
                    ce.contentEditable = "true";
                    ce.textContent = "note";
                    document.body.appendChild(ce);
                    ce.focus();
                    ce.dispatchEvent(new KeyboardEvent("keydown", { key: "Backspace", bubbles: true }));
                    ce.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
                    ce.blur();
                    document.body.removeChild(ce);
                    // Synthetic event with no key and missing target
                    let threw = false;
                    try {
                        window.amap.core._onKeyDown({});
                        window.amap.core._onKeyDown(null);
                    } catch (e) {
                        threw = true;
                    }
                    return {
                        threw,
                        edit: window.amap.core.EDIT,
                        roomCount: window.amap.core.L.rooms.length,
                    };
                }"""
            )
            self.assertFalse(ce_and_synth["threw"])
            self.assertTrue(ce_and_synth["edit"])
            self.assertEqual(ce_and_synth["roomCount"], initial_count + 1)

            # 5. Unfocused canvas shortcuts still work: Backspace deletes selected room, Ctrl+Z undoes, Escape exits edit mode
            page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
            page.keyboard.press("Backspace")
            page.wait_for_function(f"() => window.amap.core.L.rooms.length === {initial_count}")
            self.assertIsNone(page.evaluate("() => window.amap.core.selected"))

            page.keyboard.press("Control+z")
            page.wait_for_function(f"() => window.amap.core.L.rooms.length === {initial_count + 1}")

            page.keyboard.press("Escape")
            page.wait_for_function("() => window.amap.core.EDIT === false")
        finally:
            context.close()

    def test_mired_color_temp_conversion_and_bark_clamping(self):
        mired_eid = "light.living_room_lr1"
        dual_eid = "light.living_room_lr2"
        low_k_eid = "light.living_room_lr3"
        high_k_eid = "light.kitchen_ki1"
        bad_eid = "light.kitchen_ki2"

        self.mock_ha_store.reset_states(all_on=False)
        with self.mock_ha_store.lock:
            # 1. Mired-only bulb: color_temp = 370 -> 1e6 / 370 = 2702.70 -> 2703K
            self.mock_ha_store.states[mired_eid]["state"] = "on"
            self.mock_ha_store.states[mired_eid]["attributes"] = {
                "friendly_name": "Living 1 Mired",
                "supported_color_modes": ["color_temp"],
                "brightness": 180,
                "color_temp": 370,
            }
            # 2. Dual-attribute bulb: color_temp_kelvin takes precedence over color_temp
            self.mock_ha_store.states[dual_eid]["state"] = "on"
            self.mock_ha_store.states[dual_eid]["attributes"] = {
                "friendly_name": "Living 2 Dual",
                "supported_color_modes": ["color_temp"],
                "brightness": 200,
                "color_temp_kelvin": 4000,
                "color_temp": 370,
            }
            # 3. Out-of-range low Kelvin (< 2000K) -> clamps #barK fill to 0%, keeps 1800K label
            self.mock_ha_store.states[low_k_eid]["state"] = "on"
            self.mock_ha_store.states[low_k_eid]["attributes"] = {
                "friendly_name": "Living 3 Candle",
                "supported_color_modes": ["color_temp"],
                "brightness": 150,
                "color_temp_kelvin": 1800,
            }
            # 4. Out-of-range high Kelvin (> 6535K) -> clamps #barK fill to 100%, keeps 7000K label
            self.mock_ha_store.states[high_k_eid]["state"] = "on"
            self.mock_ha_store.states[high_k_eid]["attributes"] = {
                "friendly_name": "Kitchen 1 Daylight",
                "supported_color_modes": ["color_temp"],
                "brightness": 220,
                "color_temp_kelvin": 7000,
            }
            # 5. Zero / invalid color_temp -> kelvin() returns null, #barK shows 60% and em-dash
            self.mock_ha_store.states[bad_eid]["state"] = "on"
            self.mock_ha_store.states[bad_eid]["attributes"] = {
                "friendly_name": "Kitchen 2 ZeroMired",
                "supported_color_modes": ["color_temp"],
                "brightness": 180,
                "color_temp": 0,
            }

        context, page = self._open_map_page(wait_live=True)
        try:
            # --- 1. Mired-only bulb (color_temp: 370 -> 2703K) ---
            mired_ui = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.openLightSheet("{mired_eid}");
                    return {{
                        kelvin: core.kelvin("{mired_eid}"),
                        sheetK: core.sheetK,
                        sheetMode: core.sheetMode,
                        pctText: document.querySelector("#barK .pct").textContent,
                        fillWidth: document.querySelector("#barK .fill").style.width,
                    }};
                }}"""
            )
            self.assertEqual(mired_ui["kelvin"], 2703)
            self.assertEqual(mired_ui["sheetK"], 2703)
            self.assertEqual(mired_ui["sheetMode"], "kelvin")
            self.assertEqual(mired_ui["pctText"], "2703K")
            self.assertTrue(mired_ui["fillWidth"].endswith("%"), mired_ui["fillWidth"])
            mired_pct = float(mired_ui["fillWidth"][:-1])
            expected_pct = (2703 - 2000) / 4535.0 * 100.0
            self.assertGreaterEqual(mired_pct, 0.0)
            self.assertLessEqual(mired_pct, 100.0)
            self.assertAlmostEqual(mired_pct, expected_pct, places=2)

            # Presets and brightness slider send kelvin: 2703 (not 370)
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            for act in ("on", "25", "50", "100"):
                page.locator(f'#sheet button[data-act="{act}"]').click()
                page.wait_for_timeout(80)
            self._drag_bar(page, "#barB", 0.6)
            page.wait_for_timeout(120)

            with self.mock_ha_store.lock:
                mired_calls = [
                    c for c in self.mock_ha_store.service_calls
                    if c["path"] == "/api/services/light/turn_on" and c["data"].get("entity_id") == mired_eid
                ]
            self.assertGreaterEqual(len(mired_calls), 5)
            for c in mired_calls:
                self.assertEqual(c["status"], 200)
                self.assertEqual(c["data"].get("kelvin"), 2703)

            # --- 2. Dual-attribute bulb prefers color_temp_kelvin over color_temp ---
            dual_ui = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.openLightSheet("{dual_eid}");
                    return {{
                        kelvin: core.kelvin("{dual_eid}"),
                        sheetK: core.sheetK,
                        pctText: document.querySelector("#barK .pct").textContent,
                        fillWidth: document.querySelector("#barK .fill").style.width,
                    }};
                }}"""
            )
            self.assertEqual(dual_ui["kelvin"], 4000)
            self.assertEqual(dual_ui["sheetK"], 4000)
            self.assertEqual(dual_ui["pctText"], "4000K")
            dual_pct = float(dual_ui["fillWidth"][:-1])
            self.assertAlmostEqual(dual_pct, (4000 - 2000) / 4535.0 * 100.0, places=2)

            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.locator('#sheet button[data-act="50"]').click()
            page.wait_for_timeout(80)
            with self.mock_ha_store.lock:
                dual_calls = [
                    c for c in self.mock_ha_store.service_calls
                    if c["path"] == "/api/services/light/turn_on" and c["data"].get("entity_id") == dual_eid
                ]
            self.assertEqual(len(dual_calls), 1)
            self.assertEqual(dual_calls[0]["data"].get("kelvin"), 4000)

            # --- 3. Out-of-range low and high Kelvin clamp #barK width to 0%..100% ---
            low_ui = page.evaluate(
                f"""() => {{
                    window.amap.core.openLightSheet("{low_k_eid}");
                    return {{
                        pctText: document.querySelector("#barK .pct").textContent,
                        fillWidth: document.querySelector("#barK .fill").style.width,
                    }};
                }}"""
            )
            self.assertEqual(low_ui["pctText"], "1800K")
            self.assertEqual(low_ui["fillWidth"], "0%")

            high_ui = page.evaluate(
                f"""() => {{
                    window.amap.core.openLightSheet("{high_k_eid}");
                    return {{
                        pctText: document.querySelector("#barK .pct").textContent,
                        fillWidth: document.querySelector("#barK .fill").style.width,
                    }};
                }}"""
            )
            self.assertEqual(high_ui["pctText"], "7000K")
            self.assertEqual(high_ui["fillWidth"], "100%")

            # --- 4. Zero / negative / NaN / non-numeric color_temp falls back to null ---
            bad_ui = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.openLightSheet("{bad_eid}");
                    const ui = {{
                        kelvin: core.kelvin("{bad_eid}"),
                        sheetK: core.sheetK,
                        sheetMode: core.sheetMode,
                        pctText: document.querySelector("#barK .pct").textContent,
                        fillWidth: document.querySelector("#barK .fill").style.width,
                    }};
                    const edge = {{}};
                    const cases = [
                        ["zero", {{ color_temp: 0 }}],
                        ["neg", {{ color_temp: -250 }}],
                        ["nan", {{ color_temp: NaN }}],
                        ["inf", {{ color_temp: Infinity }}],
                        ["str", {{ color_temp: "370" }}],
                        ["bool", {{ color_temp: true }}],
                        ["null", {{ color_temp: null }}],
                        ["badKGoodM", {{ color_temp_kelvin: 0, color_temp: 370 }}],
                        ["strKGoodM", {{ color_temp_kelvin: "4000", color_temp: 250 }}],
                        ["floatK", {{ color_temp_kelvin: 3200.6 }}],
                    ];
                    const orig = core.states["{bad_eid}"];
                    try {{
                        for (const [label, attrs] of cases) {{
                            core.states["{bad_eid}"] = {{ state: "on", attributes: attrs }};
                            edge[label] = core.kelvin("{bad_eid}");
                        }}
                    }} finally {{
                        core.states["{bad_eid}"] = orig;
                    }}
                    return {{ ui, edge }};
                }}"""
            )
            self.assertIsNone(bad_ui["ui"]["kelvin"])
            self.assertIsNone(bad_ui["ui"]["sheetK"])
            self.assertIsNone(bad_ui["ui"]["sheetMode"])
            self.assertEqual(bad_ui["ui"]["pctText"], "\u2014")
            self.assertEqual(bad_ui["ui"]["fillWidth"], "60%")

            for label in ("zero", "neg", "nan", "inf", "str", "bool", "null"):
                self.assertIsNone(bad_ui["edge"][label], f"Expected null for {label}")
            self.assertEqual(bad_ui["edge"]["badKGoodM"], 2703)
            self.assertEqual(bad_ui["edge"]["strKGoodM"], 4000)
            self.assertEqual(bad_ui["edge"]["floatK"], 3201)

            # Preset click on zero-mired bulb omits kelvin
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.locator('#sheet button[data-act="50"]').click()
            page.wait_for_timeout(80)
            with self.mock_ha_store.lock:
                bad_calls = [
                    c for c in self.mock_ha_store.service_calls
                    if c["path"] == "/api/services/light/turn_on" and c["data"].get("entity_id") == bad_eid
                ]
            self.assertEqual(len(bad_calls), 1)
            self.assertEqual(bad_calls[0]["status"], 200)
            self.assertNotIn("kelvin", bad_calls[0]["data"])
        finally:
            context.close()

    def test_open_light_sheet_syncs_in_place_across_presets_polls_ws_and_drag(self):
        eid = "light.living_room_lr1"
        self.mock_ha_store.reset_states(all_on=False)
        with self.mock_ha_store.lock:
            st = self.mock_ha_store.states[eid]
            st["state"] = "on"
            st["attributes"] = {
                "friendly_name": "Living 1",
                "supported_color_modes": ["color_temp", "hs"],
                "brightness": 204,  # 80%
                "color_temp_kelvin": 3200,
                "hs_color": [210, 60],
                "reachable": True,
            }

        context, page = self._open_map_page(wait_live=True)
        try:
            # Open light sheet and tag DOM node to confirm in-place patching (no innerHTML wipe)
            init = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.openLightSheet("{eid}");
                    const barB = document.querySelector("#barB");
                    barB.dataset.keepNode = "1";
                    return {{
                        sheetE: core.sheetE,
                        sheetRoom: core.sheetRoom,
                        hdB: document.querySelector("#sheet .hd b").textContent,
                        hdSpan: document.querySelector("#sheet .hd span").textContent,
                        fillB: document.querySelector("#barB .fill").style.width,
                        pctB: document.querySelector("#barB .pct").textContent,
                        selLamps: Array.from(document.querySelectorAll("#gLamps g.lamp.sel")).map((g) => g.dataset.light),
                    }};
                }}"""
            )
            self.assertEqual(init["sheetE"], eid)
            self.assertIsNone(init["sheetRoom"])
            self.assertEqual(init["hdB"], "Living 1")
            self.assertEqual(init["hdSpan"], "Living Room \u00b7 on 80%")
            self.assertEqual(init["fillB"], "80%")
            self.assertEqual(init["pctB"], "80%")
            self.assertEqual(init["selLamps"], [eid])

            # 1. Tap 25% preset -> updates #sheet in place without replacing #barB
            page.locator('#sheet button[data-act="25"]').click()
            page.wait_for_function(
                '() => document.querySelector("#sheet .hd span").textContent === "Living Room \u00b7 on 25%"'
            )
            after_25 = page.evaluate(
                """() => ({
                    keepNode: document.querySelector("#barB").dataset.keepNode,
                    hdSpan: document.querySelector("#sheet .hd span").textContent,
                    fillB: document.querySelector("#barB .fill").style.width,
                    pctB: document.querySelector("#barB .pct").textContent,
                })"""
            )
            self.assertEqual(after_25["keepNode"], "1")
            self.assertEqual(after_25["fillB"], "25%")
            self.assertEqual(after_25["pctB"], "25%")

            # Tap Off preset -> updates #sheet in place to off
            page.locator('#sheet button[data-act="off"]').click()
            page.wait_for_function(
                '() => document.querySelector("#sheet .hd span").textContent === "Living Room \u00b7 off"'
            )
            after_off = page.evaluate(
                """() => ({
                    keepNode: document.querySelector("#barB").dataset.keepNode,
                    fillB: document.querySelector("#barB .fill").style.width,
                    pctB: document.querySelector("#barB .pct").textContent,
                })"""
            )
            self.assertEqual(after_off["keepNode"], "1")
            self.assertEqual(after_off["fillB"], "0%")
            self.assertEqual(after_off["pctB"], "\u2014")

            # 2. Transition to unavailable via setStates -> header shows no link, #barB shows 0% / em-dash
            after_unavail = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["{eid}"].state = "unavailable";
                    core.setStates(next);
                    return {{
                        keepNode: document.querySelector("#barB").dataset.keepNode,
                        hdSpan: document.querySelector("#sheet .hd span").textContent,
                        fillB: document.querySelector("#barB .fill").style.width,
                        pctB: document.querySelector("#barB .pct").textContent,
                    }};
                }}"""
            )
            self.assertEqual(after_unavail["keepNode"], "1")
            self.assertEqual(after_unavail["hdSpan"], "Living Room \u00b7 no link")
            self.assertEqual(after_unavail["fillB"], "0%")
            self.assertEqual(after_unavail["pctB"], "\u2014")

            # 3. WebSocket state_changed event via RestBridge.wsConnect -> updates brightness, kelvin, hue/sat, swatch, and anim chips
            ws_res = page.evaluate(
                f"""() => {{
                    const bridge = window.amap.bridge;
                    const core = window.amap.core;
                    const OrigWS = window.WebSocket;
                    const origIsProxy = bridge.isProxyBase;
                    const origToken = bridge.token;
                    const origBase = bridge.base;
                    const origWs = bridge.ws;
                    let fakeWs = null;
                    class FakeWS {{
                        constructor(url) {{
                            this.url = url;
                            this.readyState = 1;
                            this.sent = [];
                            fakeWs = this;
                        }}
                        send(msg) {{ this.sent.push(msg); }}
                        close() {{ this.readyState = 3; }}
                    }}
                    try {{
                        window.WebSocket = FakeWS;
                        bridge.isProxyBase = () => false;
                        bridge.token = "ws-test-token";
                        bridge.base = "http://127.0.0.1:8123";
                        bridge.ws = null;
                        bridge.wsConnect();
                        fakeWs.onmessage({{ data: JSON.stringify({{ type: "auth_ok" }}) }});
                        fakeWs.onmessage({{
                            data: JSON.stringify({{
                                type: "event",
                                event: {{
                                    new_state: {{
                                        entity_id: "{eid}",
                                        state: "on",
                                        attributes: {{
                                            friendly_name: "Living 1 WS",
                                            supported_color_modes: ["color_temp", "hs"],
                                            brightness: 153,
                                            color_temp_kelvin: 4500,
                                            hs_color: [225, 92],
                                            reachable: true,
                                        }},
                                    }},
                                }},
                            }}),
                        }});
                    }} finally {{
                        window.WebSocket = OrigWS;
                        bridge.isProxyBase = origIsProxy;
                        bridge.token = origToken;
                        bridge.base = origBase;
                        bridge.ws = origWs;
                    }}
                    const selSwatches = Array.from(document.querySelectorAll("#sheet .swatch.sel")).map((el) => [
                        Number(el.dataset.hue),
                        Number(el.dataset.sat),
                    ]);
                    return {{
                        keepNode: document.querySelector("#barB").dataset.keepNode,
                        hdB: document.querySelector("#sheet .hd b").textContent,
                        hdSpan: document.querySelector("#sheet .hd span").textContent,
                        fillB: document.querySelector("#barB .fill").style.width,
                        pctB: document.querySelector("#barB .pct").textContent,
                        pctK: document.querySelector("#barK .pct").textContent,
                        pctH: document.querySelector("#barH .pct").textContent,
                        pctS: document.querySelector("#barS .pct").textContent,
                        selSwatches,
                    }};
                }}"""
            )
            self.assertEqual(ws_res["keepNode"], "1")
            self.assertEqual(ws_res["hdB"], "Living 1 WS")
            self.assertEqual(ws_res["hdSpan"], "Living Room \u00b7 on 60%")
            self.assertEqual(ws_res["fillB"], "60%")
            self.assertEqual(ws_res["pctB"], "60%")
            self.assertEqual(ws_res["pctK"], "4500K")
            self.assertEqual(ws_res["pctH"], "225\u00b0")
            self.assertEqual(ws_res["pctS"], "92%")
            self.assertEqual(ws_res["selSwatches"], [[225, 92]])

            # 4. Active bar drag protection on #barB (pointerdown protects, pointercancel releases)
            drag_res = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const barB = document.querySelector("#barB");
                    const rect = barB.getBoundingClientRect();
                    barB.dispatchEvent(new PointerEvent("pointerdown", {{
                        bubbles: true,
                        pointerId: 1,
                        buttons: 1,
                        clientX: rect.left + rect.width * 0.30,
                        clientY: rect.top + rect.height * 0.5,
                    }}));
                    const draggingDuring = core._draggingBar;
                    const fillDuringBeforeSync = barB.querySelector(".fill").style.width;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["{eid}"].attributes.brightness = 255; // 100%
                    core.setStates(next);
                    const fillDuringAfterSync = barB.querySelector(".fill").style.width;

                    // pointercancel clears drag state so next sync updates #barB
                    barB.dispatchEvent(new PointerEvent("pointercancel", {{ bubbles: true, pointerId: 1 }}));
                    const draggingAfterCancel = core._draggingBar;
                    core.syncSheet();
                    const fillAfterCancelSync = barB.querySelector(".fill").style.width;
                    return {{
                        draggingDuring,
                        fillDuringBeforeSync,
                        fillDuringAfterSync,
                        draggingAfterCancel,
                        fillAfterCancelSync,
                    }};
                }}"""
            )
            self.assertEqual(drag_res["draggingDuring"], "#barB")
            self.assertEqual(drag_res["fillDuringAfterSync"], drag_res["fillDuringBeforeSync"])
            self.assertNotEqual(drag_res["fillDuringAfterSync"], "100%")
            self.assertIsNone(drag_res["draggingAfterCancel"])
            self.assertEqual(drag_res["fillAfterCancelSync"], "100%")

            # 5. Layout reload removing the open entity closes #sheet safely
            closed_res = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.L.lights = core.L.lights.filter((l) => l.e !== "{eid}");
                    core.paint();
                    return {{
                        shown: document.querySelector("#sheet").classList.contains("show"),
                        sheetE: core.sheetE,
                        sheetRoom: core.sheetRoom,
                        draggingBar: core._draggingBar,
                    }};
                }}"""
            )
            self.assertFalse(closed_res["shown"])
            self.assertIsNone(closed_res["sheetE"])
            self.assertIsNone(closed_res["sheetRoom"])
            self.assertIsNone(closed_res["draggingBar"])
        finally:
            context.close()

    def test_open_room_sheet_switches_cleanly_syncs_in_place_and_protects_drag(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            # First open a light sheet so a lamp has .sel, then switch to Kitchen room sheet
            switched = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.openLightSheet("light.living_room_lr1");
                    const selBefore = Array.from(document.querySelectorAll("#gLamps g.lamp.sel")).map((g) => g.dataset.light);
                    core.openRoomSheet("kitchen");
                    document.querySelector("#barR").dataset.keepNode = "1";
                    const selAfter = Array.from(document.querySelectorAll("#gLamps g.lamp.sel")).map((g) => g.dataset.light);
                    return {
                        selBefore,
                        selAfter,
                        sheetE: core.sheetE,
                        sheetRoom: core.sheetRoom,
                        hdB: document.querySelector("#sheet .hd b").textContent,
                        hdSpan: document.querySelector("#sheet .hd span").textContent,
                        fillR: document.querySelector("#barR .fill").style.width,
                        pR: document.querySelector("#pR").textContent,
                    };
                }"""
            )
            self.assertEqual(switched["selBefore"], ["light.living_room_lr1"])
            self.assertEqual(switched["selAfter"], [])
            self.assertIsNone(switched["sheetE"])
            self.assertEqual(switched["sheetRoom"], "kitchen")
            self.assertEqual(switched["hdB"], "Kitchen")
            self.assertEqual(switched["hdSpan"], "4/4 on")
            self.assertEqual(switched["fillR"], "71%")
            self.assertEqual(switched["pR"], "71%")

            # Click "All off" -> room sheet updates in place to 0/4 on, 0%, em-dash
            page.locator('#sheet button[data-act="off"]').click()
            page.wait_for_function(
                '() => document.querySelector("#sheet .hd span").textContent === "0/4 on"'
            )
            after_off = page.evaluate(
                """() => ({
                    keepNode: document.querySelector("#barR").dataset.keepNode,
                    hdSpan: document.querySelector("#sheet .hd span").textContent,
                    fillR: document.querySelector("#barR .fill").style.width,
                    pR: document.querySelector("#pR").textContent,
                })"""
            )
            self.assertEqual(after_off["keepNode"], "1")
            self.assertEqual(after_off["fillR"], "0%")
            self.assertEqual(after_off["pR"], "\u2014")

            # Click "50%" -> room sheet updates in place to 4/4 on, 50%
            page.locator('#sheet button[data-act="50"]').click()
            page.wait_for_function(
                '() => document.querySelector("#sheet .hd span").textContent === "4/4 on" && document.querySelector("#pR").textContent === "50%"'
            )
            after_50 = page.evaluate(
                """() => ({
                    keepNode: document.querySelector("#barR").dataset.keepNode,
                    fillR: document.querySelector("#barR .fill").style.width,
                    pR: document.querySelector("#pR").textContent,
                })"""
            )
            self.assertEqual(after_50["keepNode"], "1")
            self.assertEqual(after_50["fillR"], "50%")
            self.assertEqual(after_50["pR"], "50%")

            # Active drag on #barR protects #barR from setStates clobbering; pointerup clears drag state
            drag_room = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const barR = document.querySelector("#barR");
                    const rect = barR.getBoundingClientRect();
                    barR.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true,
                        pointerId: 2,
                        buttons: 1,
                        clientX: rect.left + rect.width * 0.25,
                        clientY: rect.top + rect.height * 0.5,
                    }));
                    const draggingDuring = core._draggingBar;
                    const fillBefore = barR.querySelector(".fill").style.width;
                    const pBefore = document.querySelector("#pR").textContent;
                    const next = JSON.parse(JSON.stringify(core.states));
                    for (const eid of ["light.kitchen_ki1", "light.kitchen_ki2", "light.kitchen_ki3", "light.kitchen_ki4"]) {
                        next[eid].state = "on";
                        next[eid].attributes.brightness = 255;
                    }
                    core.setStates(next);
                    const fillAfter = barR.querySelector(".fill").style.width;
                    const pAfter = document.querySelector("#pR").textContent;
                    barR.dispatchEvent(new PointerEvent("pointercancel", { bubbles: true, pointerId: 2 }));
                    const draggingAfter = core._draggingBar;
                    core.syncSheet();
                    return {
                        draggingDuring,
                        fillBefore,
                        fillAfter,
                        pBefore,
                        pAfter,
                        draggingAfter,
                        fillSynced: barR.querySelector(".fill").style.width,
                        pSynced: document.querySelector("#pR").textContent,
                    };
                }"""
            )
            self.assertEqual(drag_room["draggingDuring"], "#barR")
            self.assertEqual(drag_room["fillAfter"], drag_room["fillBefore"])
            self.assertEqual(drag_room["pAfter"], drag_room["pBefore"])
            self.assertIsNone(drag_room["draggingAfter"])
            self.assertEqual(drag_room["fillSynced"], "100%")
            self.assertEqual(drag_room["pSynced"], "100%")

            # Layout reload removing the open room closes #sheet safely
            removed_room = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.L.rooms = core.L.rooms.filter((r) => r.id !== "kitchen");
                    core.paint();
                    return {
                        shown: document.querySelector("#sheet").classList.contains("show"),
                        sheetRoom: core.sheetRoom,
                        sheetE: core.sheetE,
                    };
                }"""
            )
            self.assertFalse(removed_room["shown"])
            self.assertIsNone(removed_room["sheetRoom"])
            self.assertIsNone(removed_room["sheetE"])
        finally:
            context.close()

    def test_open_light_sheet_syncs_color_mode_transitions_swatches_and_drag_protection(self):
        eid = "light.living_room_lr1"
        self.mock_ha_store.reset_states(all_on=False)
        with self.mock_ha_store.lock:
            st = self.mock_ha_store.states[eid]
            st["state"] = "on"
            st["attributes"] = {
                "friendly_name": "Living 1",
                "supported_color_modes": ["color_temp", "hs"],
                "brightness": 204,  # 80%
                "hs_color": [0, 0],  # White swatch
                "reachable": True,
            }

        context, page = self._open_map_page(wait_live=True)
        try:
            # Open in HS White [0, 0] -> sheetMode is "hs" and White swatch is selected
            init = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.openLightSheet("{eid}");
                    return {{
                        sheetMode: core.sheetMode,
                        sheetH: core.sheetH,
                        sheetS: core.sheetS,
                        selSwatches: Array.from(document.querySelectorAll("#sheet .swatch.sel")).map((el) => [
                            Number(el.dataset.hue),
                            Number(el.dataset.sat),
                        ]),
                    }};
                }}"""
            )
            self.assertEqual(init["sheetMode"], "hs")
            self.assertEqual(init["sheetH"], 0)
            self.assertEqual(init["sheetS"], 0)
            self.assertEqual(init["selSwatches"], [[0, 0]])

            # 1. External HS (White [0, 0]) -> Kelvin transition clears swatch selection and resets HS
            to_kelvin = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["{eid}"].state = "on";
                    next["{eid}"].attributes = {{
                        friendly_name: "Living 1",
                        supported_color_modes: ["color_temp", "hs"],
                        brightness: 179,
                        color_temp_kelvin: 2700,
                        reachable: true,
                    }};
                    core.setStates(next);
                    return {{
                        sheetMode: core.sheetMode,
                        sheetK: core.sheetK,
                        sheetH: core.sheetH,
                        sheetS: core.sheetS,
                        pctK: document.querySelector("#barK .pct").textContent,
                        pctH: document.querySelector("#barH .pct").textContent,
                        pctS: document.querySelector("#barS .pct").textContent,
                        selSwatches: Array.from(document.querySelectorAll("#sheet .swatch.sel")).map((el) => [
                            Number(el.dataset.hue),
                            Number(el.dataset.sat),
                        ]),
                    }};
                }}"""
            )
            self.assertEqual(to_kelvin["sheetMode"], "kelvin")
            self.assertEqual(to_kelvin["sheetK"], 2700)
            self.assertEqual(to_kelvin["sheetH"], 200)
            self.assertEqual(to_kelvin["sheetS"], 0)
            self.assertEqual(to_kelvin["pctK"], "2700K")
            self.assertEqual(to_kelvin["pctH"], "200\u00b0")
            self.assertEqual(to_kelvin["pctS"], "0%")
            self.assertEqual(to_kelvin["selSwatches"], [])

            # Keep mock HA store aligned so poll/response does not revert state mid-interaction
            with self.mock_ha_store.lock:
                self.mock_ha_store.states[eid]["state"] = "on"
                self.mock_ha_store.states[eid]["attributes"] = {
                    "friendly_name": "Living 1",
                    "supported_color_modes": ["color_temp", "hs"],
                    "brightness": 179,
                    "color_temp_kelvin": 2700,
                    "reachable": True,
                }
                self.mock_ha_store.service_calls.clear()

            # #barB drag and preset taps dispatch only kelvin (no hs_color)
            self._drag_bar(page, "#barB", 0.6)
            page.wait_for_timeout(120)
            for act in ("on", "25", "50", "100"):
                page.locator(f'#sheet button[data-act="{act}"]').click()
                page.wait_for_timeout(80)

            with self.mock_ha_store.lock:
                kelvin_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
            self.assertGreaterEqual(len(kelvin_calls), 5)
            for c in kelvin_calls:
                self.assertEqual(c["status"], 200)
                self.assertEqual(c["data"].get("kelvin"), 2700)
                self.assertNotIn("hs_color", c["data"])

            # 2. External Kelvin -> HS transition updates sheetMode, selects Blue swatch [225, 92]
            to_hs = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["{eid}"].state = "on";
                    next["{eid}"].attributes = {{
                        friendly_name: "Living 1",
                        supported_color_modes: ["color_temp", "hs"],
                        brightness: 153,
                        hs_color: [225, 92],
                        reachable: true,
                    }};
                    core.setStates(next);
                    return {{
                        sheetMode: core.sheetMode,
                        sheetK: core.sheetK,
                        sheetH: core.sheetH,
                        sheetS: core.sheetS,
                        pctK: document.querySelector("#barK .pct").textContent,
                        pctH: document.querySelector("#barH .pct").textContent,
                        pctS: document.querySelector("#barS .pct").textContent,
                        selSwatches: Array.from(document.querySelectorAll("#sheet .swatch.sel")).map((el) => [
                            Number(el.dataset.hue),
                            Number(el.dataset.sat),
                        ]),
                    }};
                }}"""
            )
            self.assertEqual(to_hs["sheetMode"], "hs")
            self.assertIsNone(to_hs["sheetK"])
            self.assertEqual(to_hs["sheetH"], 225)
            self.assertEqual(to_hs["sheetS"], 92)
            self.assertEqual(to_hs["pctK"], "\u2014")
            self.assertEqual(to_hs["pctH"], "225\u00b0")
            self.assertEqual(to_hs["pctS"], "92%")
            self.assertEqual(to_hs["selSwatches"], [[225, 92]])

            with self.mock_ha_store.lock:
                self.mock_ha_store.states[eid]["state"] = "on"
                self.mock_ha_store.states[eid]["attributes"] = {
                    "friendly_name": "Living 1",
                    "supported_color_modes": ["color_temp", "hs"],
                    "brightness": 153,
                    "hs_color": [225, 92],
                    "reachable": True,
                }
                self.mock_ha_store.service_calls.clear()

            # #barB drag and preset taps dispatch only hs_color (no kelvin)
            self._drag_bar(page, "#barB", 0.7)
            page.wait_for_timeout(120)
            for act in ("on", "25", "50", "100"):
                page.locator(f'#sheet button[data-act="{act}"]').click()
                page.wait_for_timeout(80)

            with self.mock_ha_store.lock:
                hs_calls = [c for c in self.mock_ha_store.service_calls if c["path"] == "/api/services/light/turn_on"]
            self.assertGreaterEqual(len(hs_calls), 5)
            for c in hs_calls:
                self.assertEqual(c["status"], 200)
                self.assertEqual(c["data"].get("hs_color"), [225, 92])
                self.assertNotIn("kelvin", c["data"])

            # 3. External HS (Blue) -> Kelvin clears Blue swatch selection
            back_to_kelvin = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["{eid}"].state = "on";
                    next["{eid}"].attributes = {{
                        friendly_name: "Living 1",
                        supported_color_modes: ["color_temp", "hs"],
                        brightness: 204,
                        color_temp_kelvin: 4100,
                        reachable: true,
                    }};
                    core.setStates(next);
                    return {{
                        sheetMode: core.sheetMode,
                        sheetK: core.sheetK,
                        sheetH: core.sheetH,
                        sheetS: core.sheetS,
                        selSwatches: Array.from(document.querySelectorAll("#sheet .swatch.sel")).map((el) => [
                            Number(el.dataset.hue),
                            Number(el.dataset.sat),
                        ]),
                    }};
                }}"""
            )
            self.assertEqual(back_to_kelvin["sheetMode"], "kelvin")
            self.assertEqual(back_to_kelvin["sheetK"], 4100)
            self.assertEqual(back_to_kelvin["sheetH"], 200)
            self.assertEqual(back_to_kelvin["sheetS"], 0)
            self.assertEqual(back_to_kelvin["selSwatches"], [])

            # 4. External transition to off with no color attributes -> sheetMode becomes null, no swatches selected
            to_null = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const next = JSON.parse(JSON.stringify(core.states));
                    next["{eid}"].state = "off";
                    next["{eid}"].attributes = {{
                        friendly_name: "Living 1",
                        supported_color_modes: ["color_temp", "hs"],
                        reachable: true,
                    }};
                    core.setStates(next);
                    return {{
                        sheetMode: core.sheetMode,
                        selSwatches: Array.from(document.querySelectorAll("#sheet .swatch.sel")).length,
                    }};
                }}"""
            )
            self.assertIsNone(to_null["sheetMode"])
            self.assertEqual(to_null["selSwatches"], 0)

            # 5. Active drag protection on #barK, #barH, and #barS preserves sheetMode during setStates
            drag_modes = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    const startDrag = (sel, frac, pid) => {{
                        const el = document.querySelector(sel);
                        const rect = el.getBoundingClientRect();
                        el.dispatchEvent(new PointerEvent("pointerdown", {{
                            bubbles: true,
                            pointerId: pid,
                            buttons: 1,
                            clientX: rect.left + rect.width * frac,
                            clientY: rect.top + rect.height * 0.5,
                        }}));
                        return el;
                    }};
                    const pushState = (attrs) => {{
                        const next = JSON.parse(JSON.stringify(core.states));
                        next["{eid}"].state = "on";
                        next["{eid}"].attributes = Object.assign({{
                            friendly_name: "Living 1",
                            supported_color_modes: ["color_temp", "hs"],
                            brightness: 204,
                            reachable: true,
                        }}, attrs);
                        core.setStates(next);
                    }};

                    // Drag #barK -> sheetMode "kelvin" preserved against incoming HS state
                    const barK = startDrag("#barK", 0.5, 11);
                    const kDragBefore = core.sheetMode;
                    pushState({{ hs_color: [132, 85] }});
                    const kDragDuring = core.sheetMode;
                    barK.dispatchEvent(new PointerEvent("pointercancel", {{ bubbles: true, pointerId: 11 }}));
                    core.syncSheet();
                    const kDragAfter = core.sheetMode;

                    // Drag #barH -> sheetMode "hs" preserved against incoming Kelvin state
                    const barH = startDrag("#barH", 0.6, 12);
                    const hDragBefore = core.sheetMode;
                    pushState({{ color_temp_kelvin: 3000 }});
                    const hDragDuring = core.sheetMode;
                    barH.dispatchEvent(new PointerEvent("pointercancel", {{ bubbles: true, pointerId: 12 }}));
                    core.syncSheet();
                    const hDragAfter = core.sheetMode;

                    // Drag #barS -> sheetMode "hs" preserved against incoming Kelvin state
                    const barS = startDrag("#barS", 0.7, 13);
                    const sDragBefore = core.sheetMode;
                    pushState({{ color_temp_kelvin: 2900 }});
                    const sDragDuring = core.sheetMode;
                    barS.dispatchEvent(new PointerEvent("pointercancel", {{ bubbles: true, pointerId: 13 }}));
                    core.syncSheet();
                    const sDragAfter = core.sheetMode;

                    return {{
                        kDragBefore, kDragDuring, kDragAfter,
                        hDragBefore, hDragDuring, hDragAfter,
                        sDragBefore, sDragDuring, sDragAfter,
                    }};
                }}"""
            )
            self.assertEqual(drag_modes["kDragBefore"], "kelvin")
            self.assertEqual(drag_modes["kDragDuring"], "kelvin")
            self.assertEqual(drag_modes["kDragAfter"], "hs")
            self.assertEqual(drag_modes["hDragBefore"], "hs")
            self.assertEqual(drag_modes["hDragDuring"], "hs")
            self.assertEqual(drag_modes["hDragAfter"], "kelvin")
            self.assertEqual(drag_modes["sDragBefore"], "hs")
            self.assertEqual(drag_modes["sDragDuring"], "hs")
            self.assertEqual(drag_modes["sDragAfter"], "kelvin")
        finally:
            context.close()

    def test_sync_sheet_uses_strict_chrome56_es5_syntax(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()
        start = src.index("  syncSheet() {")
        end = src.index("  closeSheet() {", start)
        block = src[start:end]
        self.assertNotIn("?.", block)
        self.assertNotIn("??", block)
        self.assertNotIn("=>", block)
        self.assertNotIn("`", block)
        self.assertIsNone(re.search(r"\b(let|const)\b", block), "syncSheet must use var (ES5) instead of let/const")

        helper_start = src.index("  resolveSheetMode(")
        helper_end = src.index("  openLightSheet(", helper_start)
        helper_block = src[helper_start:helper_end]
        self.assertNotIn("?.", helper_block)
        self.assertNotIn("??", helper_block)
        self.assertNotIn("=>", helper_block)
        self.assertNotIn("`", helper_block)
        self.assertIsNone(re.search(r"\b(let|const)\b", helper_block), "resolveSheetMode must use var (ES5) instead of let/const")

    def test_pull_layout_defers_during_edit_and_drags_then_flushes_on_exit(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            result = page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const bridge = window.amap.bridge;

                    // Enter edit mode, select a room, push an undo entry
                    core.setEdit(true);
                    const firstRoom = core.L.rooms[0];
                    core.selected = firstRoom.id;
                    core.pushUndo();
                    const initialUndoLen = core.undoStack.length;
                    const origRoomName = firstRoom.name;

                    // Start an active vertex drag on the first vertex handle
                    const vtx = document.querySelector("#gEdit rect.vtx-hit");
                    const vb = vtx.getBoundingClientRect();
                    const cx = vb.left + vb.width / 2;
                    const cy = vb.top + vb.height / 2;
                    vtx.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, pointerId: 41, pointerType: "touch",
                        clientX: cx, clientY: cy, buttons: 1
                    }));
                    const actDuringVtx = Boolean(core.act && core.act.kind === "vtx");
                    const vtxRefRoom = core.act && core.act.refs && core.act.refs[0] ? core.act.refs[0].room : null;

                    // Prepare two remote layouts (second should supersede first in pending queue)
                    const remote1 = JSON.parse(JSON.stringify(core.L));
                    remote1.rooms[0].name = "Remote Stale";
                    const remote2 = JSON.parse(JSON.stringify(core.L));
                    remote2.rooms[0].name = "Remote Synced";
                    remote2.rooms[0].p = [[60, 60], [340, 60], [340, 260], [60, 260]];
                    remote2.lights[0].x = 180;
                    remote2.lights[0].y = 140;

                    const pack = (layout) => ({
                        views: [{
                            title: "internal",
                            cards: [{
                                type: "markdown",
                                content: JSON.stringify({
                                    __kind: "amap-layout-store",
                                    at: new Date().toISOString(),
                                    layout: layout
                                })
                            }]
                        }]
                    });

                    let pullCount = 0;
                    bridge.connected = true;
                    bridge.token = "test-token";
                    bridge.isProxyBase = () => false;
                    bridge._wsAuthFailed = false;
                    bridge.callWS = async () => {
                        pullCount++;
                        return pack(pullCount === 1 ? remote1 : remote2);
                    };
                    localStorage.setItem("amap_layout_at", "0");

                    // First pull arrives during active vertex drag + edit mode
                    bridge._layoutPulled = false;
                    bridge._pullingLayout = false;
                    await bridge.pullLayout();
                    const nameAfterPull1 = core.L.rooms[0].name;
                    const toastAfterPull1 = document.querySelector("#toast").textContent;
                    const actStillIntact = Boolean(core.act && core.act.kind === "vtx" && core.act.refs[0].room === vtxRefRoom);
                    const undoStillIntact = core.undoStack.length === initialUndoLen;

                    // Second pull supersedes pending layout
                    bridge._layoutPulled = false;
                    bridge._pullingLayout = false;
                    await bridge.pullLayout();
                    const pendingName = core._pendingLayout && core._pendingLayout.layout.rooms[0].name;

                    // Cancel vertex drag without saving
                    document.querySelector("#svg").dispatchEvent(new PointerEvent("pointercancel", {
                        bubbles: true, pointerId: 41, pointerType: "touch"
                    }));
                    // Still in edit mode -> still deferred
                    const nameWhileStillEdit = core.L.rooms[0].name;

                    // Exit edit mode without saving -> queued remote2 flushes
                    core.setEdit(false);
                    const nameAfterExit = core.L.rooms[0].name;
                    const selectedAfterExit = core.selected;
                    const undoLenAfterExit = core.undoStack.length;
                    const bUndoHidden = document.querySelector("#bUndo").classList.contains("hide");
                    const guidesEmpty = core.gGuides.innerHTML === "";
                    const poly = document.querySelector('#gRooms polygon.room[data-room="' + firstRoom.id + '"]');
                    const polyPoints = poly ? poly.getAttribute("points") : "";
                    const lampCore = document.querySelector('#gLamps g.lamp[data-light="' + remote2.lights[0].e + '"] circle.core');
                    const lampCx = lampCore ? lampCore.getAttribute("cx") : "";
                    const lampCy = lampCore ? lampCore.getAttribute("cy") : "";

                    return {
                        origRoomName, actDuringVtx, nameAfterPull1, toastAfterPull1,
                        actStillIntact, undoStillIntact, pendingName, nameWhileStillEdit,
                        nameAfterExit, selectedAfterExit, undoLenAfterExit, bUndoHidden,
                        guidesEmpty, polyPoints, lampCx, lampCy
                    };
                }"""
            )
            self.assertTrue(result["actDuringVtx"])
            self.assertEqual(result["nameAfterPull1"], result["origRoomName"])
            self.assertIn("queued", result["toastAfterPull1"].lower())
            self.assertTrue(result["actStillIntact"], "Active vertex drag ref must remain intact during deferred pull")
            self.assertTrue(result["undoStillIntact"], "undoStack must remain intact while pull is deferred")
            self.assertEqual(result["pendingName"], "Remote Synced")
            self.assertEqual(result["nameWhileStillEdit"], result["origRoomName"])
            self.assertEqual(result["nameAfterExit"], "Remote Synced")
            self.assertIsNone(result["selectedAfterExit"])
            self.assertEqual(result["undoLenAfterExit"], 0)
            self.assertTrue(result["bUndoHidden"])
            self.assertTrue(result["guidesEmpty"])
            self.assertEqual(result["polyPoints"], "60,60 340,60 340,260 60,260")
            self.assertEqual(result["lampCx"], "180")
            self.assertEqual(result["lampCy"], "140")
        finally:
            context.close()

    def test_local_save_and_settings_gen_discard_queued_remote_layout(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            result = page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const bridge = window.amap.bridge;
                    bridge.connected = true;
                    bridge.token = "test-token";
                    bridge.isProxyBase = () => false;
                    bridge._wsAuthFailed = false;
                    bridge.saveLayout = () => Promise.resolve({ target: "local" });

                    const pack = (layout) => ({
                        views: [{
                            title: "internal",
                            cards: [{
                                type: "markdown",
                                content: JSON.stringify({
                                    __kind: "amap-layout-store",
                                    at: new Date().toISOString(),
                                    layout: layout
                                })
                            }]
                        }]
                    });

                    // 1. Local save during edit mode discards queued remote layout
                    core.setEdit(true);
                    const remoteA = JSON.parse(JSON.stringify(core.L));
                    remoteA.rooms[0].name = "Remote Should Lose";
                    bridge.callWS = async () => pack(remoteA);
                    localStorage.setItem("amap_layout_at", "0");
                    bridge._layoutPulled = false;
                    bridge._pullingLayout = false;
                    await bridge.pullLayout();
                    const queuedBeforeSave = Boolean(core._pendingLayout);

                    core.L.rooms[0].name = "Operator Local Edit";
                    core.save();
                    const queuedAfterSave = Boolean(core._pendingLayout);
                    core.setEdit(false);
                    const nameAfterLocalSaveExit = core.L.rooms[0].name;

                    // 2. applySettings() incrementing _layoutGen discards queued remote layout
                    core.setEdit(true);
                    const remoteB = JSON.parse(JSON.stringify(core.L));
                    remoteB.rooms[0].name = "Remote Stale Gen";
                    bridge.callWS = async () => pack(remoteB);
                    localStorage.setItem("amap_layout_at", "0");
                    bridge._layoutPulled = false;
                    bridge._pullingLayout = false;
                    await bridge.pullLayout();
                    const queuedBeforeSettings = Boolean(core._pendingLayout);

                    const origConnect = bridge.connect;
                    const origCloseWS = bridge.closeWS;
                    bridge.connect = () => {};
                    bridge.closeWS = () => {};
                    bridge.applySettings({
                        token: "different-token",
                        origin: bridge.base,
                        voiceUrl: "",
                        bmode: "instant"
                    });
                    bridge.connect = origConnect;
                    bridge.closeWS = origCloseWS;

                    const queuedAfterSettings = Boolean(core._pendingLayout);
                    core.setEdit(false);
                    const nameAfterSettingsExit = core.L.rooms[0].name;

                    return {
                        queuedBeforeSave, queuedAfterSave, nameAfterLocalSaveExit,
                        queuedBeforeSettings, queuedAfterSettings, nameAfterSettingsExit
                    };
                }"""
            )
            self.assertTrue(result["queuedBeforeSave"])
            self.assertFalse(result["queuedAfterSave"])
            self.assertEqual(result["nameAfterLocalSaveExit"], "Operator Local Edit")
            self.assertTrue(result["queuedBeforeSettings"])
            self.assertFalse(result["queuedAfterSettings"])
            self.assertEqual(result["nameAfterSettingsExit"], "Operator Local Edit")
        finally:
            context.close()

    def test_set_config_repaints_static_geometry_and_syncs_or_closes_sheets_when_states_unchanged(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            result = page.evaluate(
                """() => {
                    const states = JSON.parse(JSON.stringify(window.amap.core.states));
                    const baseLayout = JSON.parse(JSON.stringify(window.amap.core.L));

                    const card = document.createElement("apartment-map-card");
                    card.style.width = "960px";
                    card.style.height = "640px";
                    document.body.appendChild(card);

                    card.setConfig({ layout: baseLayout });
                    card.hass = { states: states, callService: () => Promise.resolve() };

                    const core = card.core;
                    const kitchenRoom = core.L.rooms.find((r) => r.id === "kitchen");
                    core.openRoomSheet("kitchen");
                    core.selected = "kitchen";
                    core.pushUndo();

                    const initialPoly = core.gRooms.querySelector('polygon.room[data-room="kitchen"]').getAttribute("points");
                    const initialLampsText = core.el("#sheet .room-lamps").textContent;

                    // Update kitchen polygon, name, and move a living room lamp into kitchen while states are UNCHANGED
                    const updatedLayout = JSON.parse(JSON.stringify(baseLayout));
                    const uk = updatedLayout.rooms.find((r) => r.id === "kitchen");
                    uk.name = "Kitchen Renovated";
                    uk.p = [[20, 20], [500, 20], [500, 320], [20, 320]];
                    updatedLayout.lights = [
                        { e: "light.kitchen_ki1", x: 120, y: 120 },
                        { e: "light.living_room_lr1", x: 240, y: 160 }
                    ];

                    card.setConfig({ layout: updatedLayout });

                    const updatedPoly = core.gRooms.querySelector('polygon.room[data-room="kitchen"]').getAttribute("points");
                    const updatedSheetTitle = core.el("#sheet .hd b").textContent;
                    const updatedLampsText = core.el("#sheet .room-lamps").textContent;
                    const sheetStillOpen = core.el("#sheet").classList.contains("show");
                    const undoCleared = core.undoStack.length === 0;
                    const bUndoHidden = core.el("#bUndo").classList.contains("hide");
                    const selectedCleared = core.selected === null;

                    // Now remove kitchen room -> open room sheet must close
                    const noKitchenLayout = JSON.parse(JSON.stringify(updatedLayout));
                    noKitchenLayout.rooms = noKitchenLayout.rooms.filter((r) => r.id !== "kitchen");
                    card.setConfig({ layout: noKitchenLayout });
                    const roomSheetClosed = !core.el("#sheet").classList.contains("show") && core.sheetRoom === null;

                    // Open a light sheet, then remove that light from layout -> open light sheet must close
                    core.openLightSheet("light.kitchen_ki1");
                    const lightSheetWasOpen = core.el("#sheet").classList.contains("show") && core.sheetE === "light.kitchen_ki1";
                    const noLightLayout = JSON.parse(JSON.stringify(noKitchenLayout));
                    noLightLayout.lights = [{ e: "light.living_room_lr1", x: 240, y: 160 }];
                    noLightLayout.hidden = ["light.kitchen_ki1"];
                    card.setConfig({ layout: noLightLayout });
                    const lightSheetClosed = !core.el("#sheet").classList.contains("show") && core.sheetE === null;

                    card.remove();
                    return {
                        initialPoly, initialLampsText, updatedPoly, updatedSheetTitle,
                        updatedLampsText, sheetStillOpen, undoCleared, bUndoHidden,
                        selectedCleared, roomSheetClosed, lightSheetWasOpen, lightSheetClosed
                    };
                }"""
            )
            self.assertNotEqual(result["initialPoly"], result["updatedPoly"])
            self.assertEqual(result["updatedPoly"], "20,20 500,20 500,320 20,320")
            self.assertTrue(result["sheetStillOpen"])
            self.assertEqual(result["updatedSheetTitle"], "Kitchen Renovated")
            self.assertNotEqual(result["initialLampsText"], result["updatedLampsText"])
            self.assertIn("\u00b7", result["updatedLampsText"])
            self.assertTrue(result["undoCleared"])
            self.assertTrue(result["bUndoHidden"])
            self.assertTrue(result["selectedCleared"])
            self.assertTrue(result["roomSheetClosed"])
            self.assertTrue(result["lightSheetWasOpen"])
            self.assertTrue(result["lightSheetClosed"])
        finally:
            context.close()

    def test_active_ring_and_sheet_bar_drag_defer_external_layout_until_release(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;

                    // 1. Brightness ring drag defers external layout until pointerup
                    const lamp = document.querySelector('#gLamps g.lamp[data-light="light.kitchen_ki1"]');
                    const lb = lamp.getBoundingClientRect();
                    const lx = lb.left + lb.width / 2;
                    const ly = lb.top + lb.height / 2;
                    lamp.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, pointerId: 51, pointerType: "touch",
                        clientX: lx, clientY: ly, buttons: 1
                    }));
                    document.querySelector("#svg").dispatchEvent(new PointerEvent("pointermove", {
                        bubbles: true, pointerId: 51, pointerType: "touch",
                        clientX: lx, clientY: ly - 40, buttons: 1
                    }));
                    const ringActive = core.ringOn === true;

                    const ringNextLayout = JSON.parse(JSON.stringify(core.L));
                    ringNextLayout.rooms[0].name = "After Ring Release";
                    const appliedDuringRing = core.applyExternalLayout(ringNextLayout, { source: "config" });
                    const nameDuringRing = core.L.rooms[0].name;

                    document.querySelector("#svg").dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, pointerId: 51, pointerType: "touch",
                        clientX: lx, clientY: ly - 40, buttons: 0
                    }));
                    const nameAfterRingRelease = core.L.rooms[0].name;

                    // 2. Room sheet #barR drag defers external layout until pointerup, then updates room lamp list
                    core.openRoomSheet("kitchen");
                    const barR = document.querySelector("#barR");
                    const br = barR.getBoundingClientRect();
                    barR.dispatchEvent(new PointerEvent("pointerdown", {
                        bubbles: true, pointerId: 52, pointerType: "touch",
                        clientX: br.left + br.width * 0.5, clientY: br.top + br.height / 2, buttons: 1
                    }));
                    const draggingBar = core._draggingBar;

                    const barNextLayout = JSON.parse(JSON.stringify(core.L));
                    const bk = barNextLayout.rooms.find((r) => r.id === "kitchen");
                    bk.name = "Kitchen After Bar";
                    const appliedDuringBar = core.applyExternalLayout(barNextLayout, { source: "config" });
                    const sheetTitleDuringBar = document.querySelector("#sheet .hd b").textContent;

                    barR.dispatchEvent(new PointerEvent("pointerup", {
                        bubbles: true, pointerId: 52, pointerType: "touch",
                        clientX: br.left + br.width * 0.5, clientY: br.top + br.height / 2, buttons: 0
                    }));
                    const sheetTitleAfterBar = document.querySelector("#sheet .hd b").textContent;
                    const draggingBarAfter = core._draggingBar;

                    return {
                        ringActive, appliedDuringRing, nameDuringRing, nameAfterRingRelease,
                        draggingBar, appliedDuringBar, sheetTitleDuringBar, sheetTitleAfterBar, draggingBarAfter
                    };
                }"""
            )
            self.assertTrue(result["ringActive"])
            self.assertFalse(result["appliedDuringRing"])
            self.assertNotEqual(result["nameDuringRing"], "After Ring Release")
            self.assertEqual(result["nameAfterRingRelease"], "After Ring Release")
            self.assertEqual(result["draggingBar"], "#barR")
            self.assertFalse(result["appliedDuringBar"])
            self.assertNotEqual(result["sheetTitleDuringBar"], "Kitchen After Bar")
            self.assertEqual(result["sheetTitleAfterBar"], "Kitchen After Bar")
            self.assertIsNone(result["draggingBarAfter"])
        finally:
            context.close()

    def test_external_layout_sync_uses_strict_chrome56_es5_syntax(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

        sync_start = src.index("  isLayoutBusy() {")
        sync_end = src.index("  /* ---------- services ---------- */", sync_start)
        apply_core_start = src.index("  _applyCoreLayout(nextLayout, opts) {")
        apply_core_end = src.index("  async pullLayout() {", apply_core_start)

        for label, chunk in (
            ("MapCore external layout lifecycle", src[sync_start:sync_end]),
            ("RestBridge._applyCoreLayout", src[apply_core_start:apply_core_end]),
        ):
            self.assertNotIn("?.", chunk, f"Optional chaining found in {label}")
            self.assertNotIn("??", chunk, f"Nullish coalescing found in {label}")
            self.assertNotIn("=>", chunk, f"Arrow function found in {label}")
            self.assertNotIn("`", chunk, f"Template literal found in {label}")
            self.assertNotIn("...", chunk, f"Spread/rest found in {label}")
            self.assertIsNone(re.search(r"\b(let|const|async|await)\b", chunk), f"ES6+ keyword found in {label}")

    def test_onoff_only_light_omits_brightness_and_hides_dimming_controls(self):
        self.mock_ha_store.reset_states(all_on=False)
        onoff_id = "light.kitchen_ki1"
        empty_modes_id = "light.kitchen_ki2"
        with self.mock_ha_store.lock:
            s1 = self.mock_ha_store.states[onoff_id]
            s1["state"] = "off"
            s1["attributes"] = {
                "friendly_name": "Ki1 Relay",
                "supported_color_modes": ["onoff"],
                "reachable": True,
            }
            s2 = self.mock_ha_store.states[empty_modes_id]
            s2["state"] = "off"
            s2["attributes"] = {
                "friendly_name": "Ki2 Relay",
                "supported_color_modes": [],
                "reachable": True,
            }

        context, page = self._open_map_page(wait_live=True)
        try:
            for bmode in ("default", "transition"):
                if bmode == "transition":
                    page.evaluate('() => localStorage.setItem("amap_bmode", "transition")')
                else:
                    page.evaluate('() => localStorage.removeItem("amap_bmode")')

                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()

                page.evaluate(
                    f"""async () => {{
                        await window.amap.core.turnOn("{onoff_id}", 75);
                        await window.amap.core.turnOn("{empty_modes_id}", 50);
                        await window.amap.core.turnOn("{onoff_id}", 0);
                    }}"""
                )
                with self.mock_ha_store.lock:
                    calls = list(self.mock_ha_store.service_calls)

                turn_on_calls = [c for c in calls if c["service"] == "turn_on"]
                turn_off_calls = [c for c in calls if c["service"] == "turn_off"]
                self.assertEqual(len(turn_on_calls), 2, f"Expected 2 turn_on calls in {bmode} mode")
                for c in turn_on_calls:
                    self.assertEqual(
                        set(c["data"].keys()),
                        {"entity_id"},
                        f"onoff-only light must only receive entity_id in {bmode} mode, got {c['data']}",
                    )
                self.assertEqual(len(turn_off_calls), 1)
                self.assertEqual(turn_off_calls[0]["data"], {"entity_id": onoff_id})

            # Open sheet while off -> no #barB, no 25/50/100 presets, header shows 'off'
            sheet_off = page.evaluate(
                f"""() => {{
                    window.amap.core.openLightSheet("{onoff_id}");
                    return {{
                        span: document.querySelector("#sheet .hd span").textContent,
                        hasBarB: !!document.querySelector("#barB"),
                        acts: Array.from(document.querySelectorAll("#sheet button[data-act]")).map((b) => b.dataset.act),
                        hasAnim: !!document.querySelector("#sheet .animsec"),
                    }};
                }}"""
            )
            self.assertEqual(sheet_off["span"], "Kitchen \u00b7 off")
            self.assertFalse(sheet_off["hasBarB"])
            self.assertEqual(sheet_off["acts"], ["on", "off", "close"])
            self.assertFalse(sheet_off["hasAnim"])

            # Click On -> entity turns on without brightness, syncSheet updates header to 'Kitchen · on'
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.locator('#sheet button[data-act="on"]').click()
            page.wait_for_timeout(150)
            with self.mock_ha_store.lock:
                sheet_on_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(sheet_on_calls), 1)
            self.assertEqual(sheet_on_calls[0]["data"], {"entity_id": onoff_id})

            header_lit = page.evaluate(
                f"""() => {{
                    window.amap.core.setStates({{
                        ...window.amap.core.states,
                        "{onoff_id}": {{
                            entity_id: "{onoff_id}",
                            state: "on",
                            attributes: {{ friendly_name: "Ki1 Relay", supported_color_modes: ["onoff"], reachable: true }},
                        }},
                    }});
                    return document.querySelector("#sheet .hd span").textContent;
                }}"""
            )
            self.assertEqual(header_lit, "Kitchen \u00b7 on")
        finally:
            context.close()

    def test_pick_hs_rejects_unreachable_light_without_mutating_state(self):
        self.mock_ha_store.reset_states(all_on=False)
        eid = "light.hallway_hall"
        with self.mock_ha_store.lock:
            hall = self.mock_ha_store.states[eid]
            hall["state"] = "on"
            hall["attributes"].update(
                {
                    "brightness": 200,
                    "reachable": False,
                    "supported_color_modes": ["color_temp", "hs"],
                    "hs_color": [30, 80],
                    "color_temp_kelvin": 3200,
                }
            )

        context, page = self._open_map_page(wait_live=True)
        try:
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()

            res = page.evaluate(
                f"""() => {{
                    const core = window.amap.core;
                    core.openLightSheet("{eid}");
                    const before = {{ h: core.sheetH, s: core.sheetS, k: core.sheetK, mode: core.sheetMode }};
                    core.pickHs("{eid}", 220, 95);
                    const after = {{ h: core.sheetH, s: core.sheetS, k: core.sheetK, mode: core.sheetMode }};
                    const toast = document.querySelector("#toast");
                    return {{
                        before,
                        after,
                        toastText: toast ? toast.textContent : "",
                        toastBad: toast ? toast.classList.contains("bad") : false,
                    }};
                }}"""
            )
            self.assertEqual(res["after"], res["before"], "pickHs on unreachable light must not mutate sheet state")
            self.assertTrue(res["toastBad"], "pickHs on unreachable light must show error toast")
            self.assertIn("unreachable at the bridge", res["toastText"])
            with self.mock_ha_store.lock:
                self.assertEqual(len(self.mock_ha_store.service_calls), 0, "pickHs on unreachable light must send zero calls")
        finally:
            context.close()

    def test_sync_sheet_live_reachability_transitions_toggle_disabled_controls(self):
        self.mock_ha_store.reset_states(all_on=False)
        eid = "light.kitchen_ki1"
        with self.mock_ha_store.lock:
            ki1 = self.mock_ha_store.states[eid]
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

        context, page = self._open_map_page(wait_live=True)
        try:
            def snapshot():
                return page.evaluate(
                    """() => {
                        const s = document.querySelector("#sheet");
                        return {
                            open: s.classList.contains("show"),
                            span: s.querySelector(".hd span").textContent,
                            onDisabled: s.querySelector('button[data-act="on"]').disabled,
                            p50Disabled: s.querySelector('button[data-act="50"]').disabled,
                            closeDisabled: s.querySelector('button[data-act="close"]').disabled,
                            barBDisabled: s.querySelector("#barB").getAttribute("aria-disabled"),
                            swatchDisabled: s.querySelector(".swatch").getAttribute("aria-disabled"),
                            chipDisabled: s.querySelector(".achip:not(.stop)").getAttribute("aria-disabled"),
                        };
                    }"""
                )

            page.evaluate(f'() => window.amap.core.openLightSheet("{eid}")')
            s_init = snapshot()
            self.assertTrue(s_init["open"])
            self.assertEqual(s_init["span"], "Kitchen \u00b7 on 40%")
            self.assertFalse(s_init["onDisabled"])
            self.assertFalse(s_init["p50Disabled"])
            self.assertFalse(s_init["closeDisabled"])
            self.assertIsNone(s_init["barBDisabled"])
            self.assertIsNone(s_init["swatchDisabled"])
            self.assertIsNone(s_init["chipDisabled"])

            # Transition to unreachable while sheet stays open
            page.evaluate(
                f"""() => {{
                    const st = Object.assign({{}}, window.amap.core.states);
                    st["{eid}"] = {{
                        entity_id: "{eid}",
                        state: "unavailable",
                        attributes: Object.assign({{}}, st["{eid}"].attributes, {{ reachable: false }}),
                    }};
                    window.amap.core.setStates(st);
                }}"""
            )
            s_ur = snapshot()
            self.assertTrue(s_ur["open"], "syncSheet must keep sheet open when lamp loses link")
            self.assertEqual(s_ur["span"], "Kitchen \u00b7 no link")
            self.assertTrue(s_ur["onDisabled"])
            self.assertTrue(s_ur["p50Disabled"])
            self.assertFalse(s_ur["closeDisabled"], "Close must stay enabled when lamp loses link")
            self.assertEqual(s_ur["barBDisabled"], "true")
            self.assertEqual(s_ur["swatchDisabled"], "true")
            self.assertEqual(s_ur["chipDisabled"], "true")

            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            self._drag_bar(page, "#barB", 0.75)
            page.locator("#sheet .swatch").first.click()
            page.wait_for_timeout(100)
            with self.mock_ha_store.lock:
                self.assertEqual(len(self.mock_ha_store.service_calls), 0)

            # Transition back to reachable while sheet stays open
            page.evaluate(
                f"""() => {{
                    const st = Object.assign({{}}, window.amap.core.states);
                    st["{eid}"] = {{
                        entity_id: "{eid}",
                        state: "on",
                        attributes: Object.assign({{}}, st["{eid}"].attributes, {{ reachable: true, brightness: 102 }}),
                    }};
                    window.amap.core.setStates(st);
                }}"""
            )
            s_back = snapshot()
            self.assertTrue(s_back["open"])
            self.assertEqual(s_back["span"], "Kitchen \u00b7 on 40%")
            self.assertFalse(s_back["onDisabled"])
            self.assertFalse(s_back["p50Disabled"])
            self.assertFalse(s_back["closeDisabled"])
            self.assertIsNone(s_back["barBDisabled"])
            self.assertIsNone(s_back["swatchDisabled"])
            self.assertIsNone(s_back["chipDisabled"])

            # Controls work again immediately without reopening the sheet
            page.locator('#sheet button[data-act="50"]').click()
            page.wait_for_timeout(150)
            with self.mock_ha_store.lock:
                recovery_calls = [
                    c for c in self.mock_ha_store.service_calls
                    if c["service"] == "turn_on" and c["data"].get("entity_id") == eid
                ]
            self.assertEqual(len(recovery_calls), 1)
            self.assertEqual(recovery_calls[0]["data"].get("brightness"), 127)
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
