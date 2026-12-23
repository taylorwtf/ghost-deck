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

    def reset_states(self, all_on=True, kitchen_on=None, attr_overrides=None):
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
                if attr_overrides and eid in attr_overrides:
                    attrs.update(attr_overrides[eid])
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
                    err_msg = None
                    if "brightness" in data:
                        b = data["brightness"]
                        if b is None or isinstance(b, bool) or not isinstance(b, (int, float)) or b < 1 or b > 255:
                            status = 400
                            err_msg = "expected int for dictionary value @ data['brightness']"
                    if status == 200 and "kelvin" in data:
                        k = data["kelvin"]
                        if k is None or isinstance(k, bool) or not isinstance(k, (int, float)) or k < 1000 or k > 12000:
                            status = 400
                            err_msg = "value must be at least 1000 for dictionary value @ data['kelvin']"
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "path": self.path, "data": data, "status": status}
                        )
                        if status == 200 and data.get("entity_id") in store.states:
                            st = store.states[data["entity_id"]]
                            st["state"] = "on"
                            if "brightness" in data:
                                st["attributes"]["brightness"] = data["brightness"]
                            if "kelvin" in data:
                                st["attributes"]["color_temp_kelvin"] = data["kelvin"]
                    if status != 200:
                        self._send_json(400, {"message": err_msg})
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

    def test_kelvin_conversion_precedence_and_turn_on_guards(self):
        self.mock_ha_store.reset_states(
            all_on=True,
            attr_overrides={
                "light.living_room_lr1": {
                    "supported_color_modes": ["color_temp"],
                    "color_temp": 370,
                },
            },
        )
        context, page = self._open_map_page(wait_live=True)
        try:
            kelvin_results = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const cases = {
                        prefer_kelvin: { color_temp_kelvin: 2700, color_temp: 370 },
                        round_kelvin: { color_temp_kelvin: 2700.6, color_temp: 370 },
                        mired_370: { color_temp: 370 },
                        mired_500: { color_temp: 500 },
                        mired_153: { color_temp: 153 },
                        fallback_on_null_k: { color_temp_kelvin: null, color_temp: 370 },
                        fallback_on_zero_k: { color_temp_kelvin: 0, color_temp: 370 },
                        fallback_on_neg_k: { color_temp_kelvin: -500, color_temp: 500 },
                        fallback_on_bad_k: { color_temp_kelvin: "abc", color_temp: 153 },
                        mired_zero: { color_temp: 0 },
                        mired_neg: { color_temp: -100 },
                        mired_null: { color_temp: null },
                        mired_nan: { color_temp: NaN },
                        mired_inf: { color_temp: Infinity },
                        mired_str_bad: { color_temp: "abc" },
                        mired_str_empty: { color_temp: "" },
                        mired_bool: { color_temp: true },
                        both_missing: {}
                    };
                    const out = {};
                    for (const key of Object.keys(cases)) {
                        const eid = "light.__test_" + key;
                        core.states[eid] = { entity_id: eid, state: "on", attributes: cases[key] };
                        out[key] = core.kelvin(eid);
                    }
                    out.missing_entity = core.kelvin("light.__does_not_exist");
                    return out;
                }"""
            )
            self.assertEqual(kelvin_results["prefer_kelvin"], 2700)
            self.assertEqual(kelvin_results["round_kelvin"], 2701)
            self.assertEqual(kelvin_results["mired_370"], 2703)
            self.assertEqual(kelvin_results["mired_500"], 2000)
            self.assertEqual(kelvin_results["mired_153"], 6536)
            self.assertEqual(kelvin_results["fallback_on_null_k"], 2703)
            self.assertEqual(kelvin_results["fallback_on_zero_k"], 2703)
            self.assertEqual(kelvin_results["fallback_on_neg_k"], 2000)
            self.assertEqual(kelvin_results["fallback_on_bad_k"], 6536)
            for null_key in (
                "mired_zero",
                "mired_neg",
                "mired_null",
                "mired_nan",
                "mired_inf",
                "mired_str_bad",
                "mired_str_empty",
                "mired_bool",
                "both_missing",
                "missing_entity",
            ):
                self.assertIsNone(kelvin_results[null_key], null_key)

            # Verify turnOn() attaches kelvin only for finite positive numbers on canTemp lights
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.evaluate(
                """async () => {
                    const core = window.amap.core;
                    const tempId = "light.living_room_lr1";
                    const brightOnlyId = "light.living_room_lr2";
                    for (const bad of [0, -100, NaN, Infinity, -Infinity, null, undefined, "370", true]) {
                        await core.turnOn(tempId, 50, bad);
                    }
                    await core.turnOn(tempId, 50, 2703);
                    await core.turnOn(brightOnlyId, 50, 2703);
                }"""
            )
            with self.mock_ha_store.lock:
                calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(calls), 11)
            for idx in range(9):
                self.assertEqual(calls[idx]["status"], 200, f"bad kelvin idx={idx}")
                self.assertNotIn("kelvin", calls[idx]["data"], f"bad kelvin idx={idx}")
            self.assertEqual(calls[9]["status"], 200)
            self.assertEqual(calls[9]["data"]["kelvin"], 2703)
            self.assertEqual(calls[10]["status"], 200)
            self.assertNotIn("kelvin", calls[10]["data"])
        finally:
            context.close()

    def test_light_sheet_mired_conversion_clamped_slider_and_payloads(self):
        self.mock_ha_store.reset_states(
            all_on=True,
            attr_overrides={
                "light.living_room_lr1": {
                    "supported_color_modes": ["color_temp"],
                    "color_temp": 370,
                },
                "light.living_room_lr2": {
                    "supported_color_modes": ["color_temp"],
                    "color_temp_kelvin": 1500,
                },
                "light.living_room_lr3": {
                    "supported_color_modes": ["color_temp"],
                    "color_temp_kelvin": 8000,
                },
                "light.office_office_1": {
                    "supported_color_modes": ["color_temp"],
                    "color_temp": 0,
                },
            },
        )
        context, page = self._open_map_page(wait_live=True)
        try:
            # 1. Mired-only light (370 mireds -> 2703K) renders accurate label and clamped positive #barK width
            page.evaluate('() => window.amap.core.openLightSheet("light.living_room_lr1")')
            bar_k_info = page.evaluate(
                """() => {
                    const fill = document.querySelector("#barK .fill");
                    const pct = document.querySelector("#barK .pct");
                    return {
                        sheetK: window.amap.core.sheetK,
                        widthStyle: fill ? fill.style.width : null,
                        label: pct ? pct.textContent : null
                    };
                }"""
            )
            self.assertEqual(bar_k_info["sheetK"], 2703)
            self.assertEqual(bar_k_info["label"], "2703K")
            width_pct = float(bar_k_info["widthStyle"].rstrip("%"))
            expected_pct = (2703 - 2000) / 4535 * 100
            self.assertGreaterEqual(width_pct, 0.0)
            self.assertLessEqual(width_pct, 100.0)
            self.assertAlmostEqual(width_pct, expected_pct, places=2)

            # 2. Clicking #barB sends valid kelvin (2703, not 370)
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            bar_b = page.locator("#barB")
            with page.expect_response(lambda r: "/api/ha/services/light/turn_on" in r.url or "/api/services/light/turn_on" in r.url):
                bar_b.click(position={"x": 120, "y": 20})
            page.wait_for_timeout(150)
            with self.mock_ha_store.lock:
                bar_b_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertGreaterEqual(len(bar_b_calls), 1)
            for call in bar_b_calls:
                self.assertEqual(call["status"], 200)
                self.assertEqual(call["data"]["kelvin"], 2703)

            # 3. Preset buttons (On, 25%, 50%, 100%) send valid kelvin (2703)
            for act in ("on", "25", "50", "100"):
                with self.mock_ha_store.lock:
                    self.mock_ha_store.service_calls.clear()
                with page.expect_response(lambda r: "/api/ha/services/light/turn_on" in r.url or "/api/services/light/turn_on" in r.url):
                    page.locator(f'#sheet button[data-act="{act}"]').click()
                with self.mock_ha_store.lock:
                    preset_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
                self.assertEqual(len(preset_calls), 1, f"preset {act}")
                self.assertEqual(preset_calls[0]["status"], 200, f"preset {act}")
                self.assertEqual(preset_calls[0]["data"]["kelvin"], 2703, f"preset {act}")

            # 4. Out-of-range low Kelvin (1500K) clamps #barK width to 0% while keeping label exact
            page.evaluate('() => window.amap.core.openLightSheet("light.living_room_lr2")')
            low_info = page.evaluate(
                """() => ({
                    width: document.querySelector("#barK .fill").style.width,
                    label: document.querySelector("#barK .pct").textContent
                })"""
            )
            self.assertEqual(low_info["width"], "0%")
            self.assertEqual(low_info["label"], "1500K")

            # 5. Out-of-range high Kelvin (8000K) clamps #barK width to 100% while keeping label exact
            page.evaluate('() => window.amap.core.openLightSheet("light.living_room_lr3")')
            high_info = page.evaluate(
                """() => ({
                    width: document.querySelector("#barK .fill").style.width,
                    label: document.querySelector("#barK .pct").textContent
                })"""
            )
            self.assertEqual(high_info["width"], "100%")
            self.assertEqual(high_info["label"], "8000K")

            # 6. Invalid mired (color_temp: 0) yields null sheetK, fallback 60% width, dash label, and omits kelvin on preset
            page.evaluate('() => window.amap.core.openLightSheet("light.office_office_1")')
            invalid_info = page.evaluate(
                """() => ({
                    sheetK: window.amap.core.sheetK,
                    width: document.querySelector("#barK .fill").style.width,
                    label: document.querySelector("#barK .pct").textContent
                })"""
            )
            self.assertIsNone(invalid_info["sheetK"])
            self.assertEqual(invalid_info["width"], "60%")
            self.assertEqual(invalid_info["label"], "\u2014")

            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            with page.expect_response(lambda r: "/api/ha/services/light/turn_on" in r.url or "/api/services/light/turn_on" in r.url):
                page.locator('#sheet button[data-act="50"]').click()
            with self.mock_ha_store.lock:
                inv_calls = [c for c in self.mock_ha_store.service_calls if c["service"] == "turn_on"]
            self.assertEqual(len(inv_calls), 1)
            self.assertEqual(inv_calls[0]["status"], 200)
            self.assertNotIn("kelvin", inv_calls[0]["data"])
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
