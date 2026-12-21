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
        self.fail_after = None
        self.fail_paths = set()
        self._ok_service_calls = 0
        self.reset_states(all_on=True)

    def reset_states(self, all_on=True, kitchen_on=None):
        with self.lock:
            self.states = {}
            self.service_calls = []
            self.fail_after = None
            self.fail_paths = set()
            self._ok_service_calls = 0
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

    def inject_502(self, fail_after=None, fail_paths=None):
        with self.lock:
            self.fail_after = fail_after
            self.fail_paths = set(fail_paths or ())
            self._ok_service_calls = 0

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

                def _should_fail_502():
                    if self.path in store.fail_paths:
                        return True
                    if store.fail_after is not None and store._ok_service_calls >= store.fail_after:
                        return True
                    return False

                if self.path.startswith("/api/services/script/"):
                    script_name = self.path[len("/api/services/script/"):]
                    with store.lock:
                        if _should_fail_502():
                            store.service_calls.append(
                                {"domain": "script", "service": script_name, "path": self.path, "data": data, "status": 502}
                            )
                            status = 502
                        else:
                            store._ok_service_calls += 1
                            store.service_calls.append(
                                {"domain": "script", "service": script_name, "path": self.path, "data": data, "status": 200}
                            )
                            status = 200
                    if status != 200:
                        self._send_json(502, {"message": "Bad Gateway"})
                    else:
                        self._send_json(200, [])
                    return

                if self.path == "/api/services/light/turn_on":
                    status = 200
                    if "brightness" in data:
                        b = data["brightness"]
                        if b is None or isinstance(b, bool) or not isinstance(b, (int, float)) or b < 1 or b > 255:
                            status = 400
                    with store.lock:
                        if status == 200 and _should_fail_502():
                            status = 502
                        store.service_calls.append(
                            {"domain": "light", "service": "turn_on", "path": self.path, "data": data, "status": status}
                        )
                        if status == 200:
                            store._ok_service_calls += 1
                            if data.get("entity_id") in store.states:
                                st = store.states[data["entity_id"]]
                                st["state"] = "on"
                                if "brightness" in data:
                                    st["attributes"]["brightness"] = data["brightness"]
                    if status == 502:
                        self._send_json(502, {"message": "Bad Gateway"})
                    elif status != 200:
                        self._send_json(400, {"message": "expected int for dictionary value @ data['brightness']"})
                    else:
                        self._send_json(200, [])
                    return

                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        status = 502 if _should_fail_502() else 200
                        store.service_calls.append(
                            {"domain": "light", "service": "turn_off", "path": self.path, "data": data, "status": status}
                        )
                        if status == 200:
                            store._ok_service_calls += 1
                            if data.get("entity_id") in store.states:
                                st = store.states[data["entity_id"]]
                                st["state"] = "off"
                                st["attributes"].pop("brightness", None)
                    if status != 200:
                        self._send_json(502, {"message": "Bad Gateway"})
                    else:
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

    def test_offline_run_scene_blocks_scripts_and_lamps(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            page.evaluate(
                "() => { window.amap.bridge.connected = false; window.amap.bridge.lastError = 'Home Assistant offline (HTTP 502)'; }"
            )
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()

            # 1. Header Goodnight button while offline must send zero service calls (no script.goodnight_fade, no lights)
            page.locator('#sceneBtns button.scene', has_text="Goodnight").click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("Goodnight")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertIn("bad", toast_cls.split())
            self.assertEqual(toast_text, "Goodnight: Home Assistant offline (HTTP 502)")
            with self.mock_ha_store.lock:
                self.assertEqual(self.mock_ha_store.service_calls, [])

            # 2. window.amapIntent.scene("Goodnight") while offline must also be blocked
            page.evaluate("() => { window.amap.bridge.lastError = null; }")
            page.evaluate('() => window.amapIntent.scene("Goodnight")')
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent === "Goodnight: Home Assistant offline"'
            )
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertIn("bad", toast_cls.split())
            with self.mock_ha_store.lock:
                self.assertEqual(self.mock_ha_store.service_calls, [])

            # 3. Missing sc.name fallback and null sc guard
            page.evaluate("() => window.amap.core.runScene({})")
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent === "scene: Home Assistant offline"'
            )
            self.assertIn("bad", (page.locator("#toast").get_attribute("class") or "").split())
            page.evaluate("() => window.amap.core.runScene(null)")
            with self.mock_ha_store.lock:
                self.assertEqual(self.mock_ha_store.service_calls, [])
        finally:
            context.close()

    def test_live_run_scene_goodnight_and_movie(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()

            page.locator('#sceneBtns button.scene', has_text="Goodnight").click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("untouched rooms left alone")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertNotIn("bad", toast_cls.split())
            self.assertEqual(
                toast_text,
                "Goodnight \u00b7 1 on / 12 off / Bedroom fading out over 30 min \u00b7 untouched rooms left alone",
            )
            with self.mock_ha_store.lock:
                calls = list(self.mock_ha_store.service_calls)
            script_calls = [c for c in calls if c.get("domain") == "script"]
            self.assertEqual(len(script_calls), 1)
            self.assertEqual(script_calls[0]["service"], "goodnight_fade")
            on_calls = [c for c in calls if c.get("service") == "turn_on"]
            off_calls = [c for c in calls if c.get("service") == "turn_off"]
            self.assertEqual(len(on_calls), 1)
            self.assertEqual(on_calls[0]["data"]["entity_id"], "light.hallway_hall")
            self.assertEqual(len(off_calls), 12)

            # Live Movie via amapIntent
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            page.evaluate('() => window.amapIntent.scene("Movie")')
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("Movie")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertNotIn("bad", toast_cls.split())
            self.assertEqual(
                toast_text,
                "Movie \u00b7 5 on / 12 off \u00b7 untouched rooms left alone",
            )
        finally:
            context.close()

    def test_mid_batch_http_502_failures_in_run_scene_room_action_and_all_off(self):
        self.mock_ha_store.reset_states(all_on=True)
        context, page = self._open_map_page(wait_live=True)
        try:
            # 1. Mid-batch HTTP 502 in runScene(): script + 2 living room lamps succeed, remaining 11 lamps return 502
            with self.mock_ha_store.lock:
                self.mock_ha_store.service_calls.clear()
            self.mock_ha_store.inject_502(fail_after=3)
            page.locator('#sceneBtns button.scene', has_text="Goodnight").click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("Goodnight") && document.querySelector("#toast").textContent.includes("failed")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertIn("bad", toast_cls.split())
            self.assertEqual(toast_text, "Goodnight \u00b7 0 on / 2 off / Bedroom fading \u00b7 11 failed")

            # 2. Script-only failure in runScene() (HTTP 502 on script/goodnight_fade, lamps succeed)
            self.mock_ha_store.reset_states(all_on=True)
            self.mock_ha_store.inject_502(fail_paths={"/api/services/script/goodnight_fade"})
            page.evaluate('() => window.amapIntent.scene("Goodnight")')
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("Goodnight") && document.querySelector("#toast").textContent.includes("1 failed")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertIn("bad", toast_cls.split())
            self.assertEqual(toast_text, "Goodnight \u00b7 1 on / 12 off \u00b7 1 failed")

            # 3. Mid-batch HTTP 502 in roomAction(): 2 of 4 Kitchen lamps succeed, 2 return 502
            self.mock_ha_store.reset_states(all_on=True, kitchen_on=False)
            page.evaluate('() => window.amap.bridge.poll()')
            page.wait_for_function('() => !window.amap.core.isOn("light.kitchen_ki1")')
            self.mock_ha_store.inject_502(fail_after=2)
            page.evaluate('() => window.amap.core.openRoomSheet("kitchen")')
            page.locator('#sheet button[data-act="on"]').click()
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("Kitchen") && document.querySelector("#toast").textContent.includes("failed")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertIn("bad", toast_cls.split())
            self.assertEqual(toast_text, "Kitchen \u00b7 100% \u00b7 2/4 lamps (2 failed)")

            # 4. Mid-batch HTTP 502 in allOff(): 3 of 17 lamps succeed, 14 return 502
            self.mock_ha_store.reset_states(all_on=True)
            page.evaluate('() => window.amap.bridge.poll()')
            page.wait_for_function('() => window.amap.core.isOn("light.kitchen_ki1")')
            self.mock_ha_store.inject_502(fail_after=3)
            page.evaluate("() => window.amapIntent.allOff()")
            page.wait_for_function(
                '() => document.querySelector("#toast").textContent.includes("all off") && document.querySelector("#toast").textContent.includes("failed")'
            )
            toast_text = page.locator("#toast").text_content()
            toast_cls = page.locator("#toast").get_attribute("class") or ""
            self.assertIn("bad", toast_cls.split())
            self.assertEqual(toast_text, "all off \u00b7 3/17 lamps (14 failed)")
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
