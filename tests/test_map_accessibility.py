import json
import os
import re
import shutil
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

AXE_PATH = "/tmp/axe/node_modules/axe-core/axe.min.js"


class MockMapHAHandler(BaseHTTPRequestHandler):
    service_calls = []
    states = []

    def log_message(self, *args):
        pass

    def _send_json(self, code, obj):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/api/states":
            self._send_json(200, MockMapHAHandler.states)
            return
        if self.path.startswith("/api/states/"):
            eid = self.path.split("/api/states/", 1)[1]
            for st in MockMapHAHandler.states:
                if st["entity_id"] == eid:
                    self._send_json(200, st)
                    return
            self._send_json(404, {"message": "not found"})
            return
        self._send_json(200, {})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
        MockMapHAHandler.service_calls.append({"path": self.path, "body": body})
        eid = body.get("entity_id")
        if eid:
            for st in MockMapHAHandler.states:
                if st["entity_id"] == eid:
                    if self.path.endswith("/turn_off"):
                        st["state"] = "off"
                        st["attributes"].pop("brightness", None)
                    elif self.path.endswith("/turn_on"):
                        st["state"] = "on"
                        if "brightness" in body:
                            st["attributes"]["brightness"] = body["brightness"]
                        else:
                            st["attributes"].setdefault("brightness", 204)
                        if "hs_color" in body:
                            st["attributes"]["hs_color"] = body["hs_color"]
                        if "kelvin" in body:
                            st["attributes"]["color_temp_kelvin"] = body["kelvin"]
        self._send_json(200, [])


def _default_states():
    return [
        {
            "entity_id": "light.living_room_lr1",
            "state": "on",
            "attributes": {
                "friendly_name": "Living 1",
                "brightness": 204,
                "supported_color_modes": ["hs", "color_temp"],
                "hs_color": [38, 80],
                "color_temp_kelvin": 3200,
            },
        },
        {
            "entity_id": "light.living_room_lr2",
            "state": "off",
            "attributes": {
                "friendly_name": "Living 2",
                "supported_color_modes": ["brightness"],
            },
        },
        {
            "entity_id": "light.kitchen_ki1",
            "state": "on",
            "attributes": {
                "friendly_name": "Kitchen 1",
                "brightness": 128,
                "supported_color_modes": ["brightness"],
            },
        },
        {
            "entity_id": "light.bedroom_be1",
            "state": "unavailable",
            "attributes": {
                "friendly_name": "Bed 1",
                "supported_color_modes": ["brightness"],
            },
        },
    ]


class TestMapAccessibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_a11y_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("test-ha-token\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.deck_token = "test-deck-a11y-token"
        deck_server.AUTH_TOKEN = cls.deck_token

        MockMapHAHandler.states = _default_states()
        MockMapHAHandler.service_calls = []
        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), MockMapHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"

        cls.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.deck_thread = threading.Thread(target=cls.deck_srv.serve_forever, daemon=True)
        cls.deck_thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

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
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def setUp(self):
        MockMapHAHandler.states = _default_states()
        MockMapHAHandler.service_calls = []

    def _open_map_page(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.route("http://172.20.10.5:8321/**", lambda route: route.abort())
        url = f"http://127.0.0.1:{self.deck_srv.server_port}/map/?deck_token={self.deck_token}"
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_selector("#svg polygon.room")
        page.wait_for_selector("#tray button.item")
        page.wait_for_function(
            "() => window.amap && window.amap.core && window.amap.core.statesLoaded"
        )
        return ctx, page

    def _run_axe(self, page, include_selector=None):
        if not os.path.exists(AXE_PATH):
            self.skipTest(f"axe-core not installed at {AXE_PATH}")
        with open(AXE_PATH, "r", encoding="utf-8") as f:
            axe_src = f.read()
        page.add_script_tag(content=axe_src)
        if include_selector:
            return page.evaluate(
                "(sel) => axe.run(document.querySelector(sel))",
                include_selector,
            )
        return page.evaluate("() => axe.run()")

    def test_chrome56_source_guardrails(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = re.sub(r"/\*[\s\S]*?\*/", "", f.read())
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = re.sub(r"<!--[\s\S]*?-->", "", f.read())
        self.assertNotIn("<dialog", js)
        self.assertNotIn(".showModal(", js)
        self.assertNotIn(" inert", js)
        self.assertNotIn("<dialog", html)
        self.assertNotIn(" inert", html)

    def test_dom_aria_names_roles_and_labels(self):
        ctx, page = self._open_map_page()
        try:
            info = page.evaluate(
                """() => {
                    const q = (s) => document.querySelector(s);
                    const labelFor = (id) => {
                        const l = document.querySelector('label[for="' + id + '"]');
                        return l ? l.textContent.trim() : "";
                    };
                    const svgsInBtns = Array.from(document.querySelectorAll("header button svg, .brand svg")).map(
                        (s) => ({ ah: s.getAttribute("aria-hidden"), f: s.getAttribute("focusable") })
                    );
                    return {
                        bUndo: q("#bUndo").getAttribute("aria-label"),
                        bGear: q("#bGear").getAttribute("aria-label"),
                        bHome: q("#bHome").getAttribute("aria-label"),
                        tokLabel: labelFor("tok"),
                        originLabel: labelFor("origin"),
                        bmodeLabel: labelFor("bmode"),
                        fileInLabel: labelFor("fileIn"),
                        jsonInLabel: labelFor("jsonIn"),
                        dlgSettingsRole: q("#dlgSettings").getAttribute("role"),
                        dlgSettingsModal: q("#dlgSettings").getAttribute("aria-modal"),
                        dlgSettingsLabelledBy: q("#dlgSettings").getAttribute("aria-labelledby"),
                        dlgSettingsTitle: q("#dlgSettingsTitle").textContent.trim(),
                        dlgImportRole: q("#dlgImport").getAttribute("role"),
                        dlgImportModal: q("#dlgImport").getAttribute("aria-modal"),
                        dlgImportLabelledBy: q("#dlgImport").getAttribute("aria-labelledby"),
                        dlgImportTitle: q("#dlgImportTitle").textContent.trim(),
                        svgRole: q("#svg").getAttribute("role"),
                        svgLabel: q("#svg").getAttribute("aria-label"),
                        svgTitle: q("#svg > title") ? q("#svg > title").textContent.trim() : "",
                        svgTabindex: q("#svg").getAttribute("tabindex"),
                        toastRole: q("#toast").getAttribute("role"),
                        toastLive: q("#toast").getAttribute("aria-live"),
                        trayTabindex: q("#tray").getAttribute("tabindex"),
                        trayItemTag: q("#tray .item").tagName,
                        trayItemLabel: q("#tray .item").getAttribute("aria-label"),
                        roomRole: q("#gRooms polygon.room").getAttribute("role"),
                        roomTabindex: q("#gRooms polygon.room").getAttribute("tabindex"),
                        roomLabel: q("#gRooms polygon.room").getAttribute("aria-label"),
                        lampRole: q("#gLamps g.lamp").getAttribute("role"),
                        lampTabindex: q("#gLamps g.lamp").getAttribute("tabindex"),
                        lampLabel: q("#gLamps g.lamp").getAttribute("aria-label"),
                        lampPressed: q("#gLamps g.lamp").getAttribute("aria-pressed"),
                        svgsInBtns,
                    };
                }"""
            )
            self.assertEqual(info["bUndo"], "Undo")
            self.assertEqual(info["bGear"], "Connection")
            self.assertEqual(info["bHome"], "Reset view")
            self.assertTrue(info["tokLabel"])
            self.assertTrue(info["originLabel"])
            self.assertTrue(info["bmodeLabel"])
            self.assertTrue(info["fileInLabel"])
            self.assertTrue(info["jsonInLabel"])
            self.assertEqual(info["dlgSettingsRole"], "dialog")
            self.assertEqual(info["dlgSettingsModal"], "true")
            self.assertEqual(info["dlgSettingsLabelledBy"], "dlgSettingsTitle")
            self.assertEqual(info["dlgSettingsTitle"], "Connection")
            self.assertEqual(info["dlgImportRole"], "dialog")
            self.assertEqual(info["dlgImportModal"], "true")
            self.assertEqual(info["dlgImportLabelledBy"], "dlgImportTitle")
            self.assertEqual(info["dlgImportTitle"], "Import layout")
            self.assertIn(info["svgRole"], ("group", "application"))
            self.assertTrue(info["svgLabel"])
            self.assertTrue(info["svgTitle"])
            self.assertEqual(info["svgTabindex"], "0")
            self.assertEqual(info["toastRole"], "status")
            self.assertEqual(info["toastLive"], "polite")
            self.assertEqual(info["trayTabindex"], "0")
            self.assertEqual(info["trayItemTag"], "BUTTON")
            self.assertIn("Living 1", info["trayItemLabel"])
            self.assertEqual(info["roomRole"], "button")
            self.assertEqual(info["roomTabindex"], "0")
            self.assertTrue(info["roomLabel"])
            self.assertEqual(info["lampRole"], "button")
            self.assertEqual(info["lampTabindex"], "0")
            self.assertIn("Living 1", info["lampLabel"])
            self.assertEqual(info["lampPressed"], "true")
            self.assertTrue(info["svgsInBtns"])
            for s in info["svgsInBtns"]:
                self.assertEqual(s["ah"], "true")
                self.assertEqual(s["f"], "false")
        finally:
            ctx.close()

    def test_axe_core_zero_target_violations(self):
        ctx, page = self._open_map_page()
        target_rules = {
            "select-name",
            "button-name",
            "label",
            "scrollable-region-focusable",
            "label-content-name-mismatch",
        }
        try:
            # 1. Main /map/ view
            res_main = self._run_axe(page)
            bad_main = [v["id"] for v in res_main["violations"] if v["id"] in target_rules]
            self.assertEqual(bad_main, [], f"Main view axe violations: {res_main['violations']}")

            # 2. Settings dialog open
            page.locator("#bGear").click()
            page.wait_for_selector("#dlgSettings:not(.hide)")
            res_settings = self._run_axe(page, "#dlgSettings")
            bad_settings = [v["id"] for v in res_settings["violations"] if v["id"] in target_rules]
            self.assertEqual(bad_settings, [], f"Settings dialog axe violations: {res_settings['violations']}")
            page.keyboard.press("Escape")

            # 3. Light sheet open (color + temp capable lamp)
            page.locator('#tray button.item[data-light="light.living_room_lr1"]').click()
            page.wait_for_selector("#sheet.show")
            res_sheet = self._run_axe(page, "#sheet")
            bad_sheet = [v["id"] for v in res_sheet["violations"] if v["id"] in target_rules]
            self.assertEqual(bad_sheet, [], f"Light sheet axe violations: {res_sheet['violations']}")
            page.keyboard.press("Escape")

            # 4. Edit mode + Import dialog
            page.locator("#bEdit").click()
            page.wait_for_selector("#imp")
            res_edit = self._run_axe(page)
            bad_edit = [v["id"] for v in res_edit["violations"] if v["id"] in target_rules]
            self.assertEqual(bad_edit, [], f"Edit mode axe violations: {res_edit['violations']}")

            page.locator("#imp").click()
            page.wait_for_selector("#dlgImport:not(.hide)")
            res_import = self._run_axe(page, "#dlgImport")
            bad_import = [v["id"] for v in res_import["violations"] if v["id"] in target_rules]
            self.assertEqual(bad_import, [], f"Import dialog axe violations: {res_import['violations']}")
        finally:
            ctx.close()

    def test_modal_focus_trap_and_escape_restoration(self):
        ctx, page = self._open_map_page()
        try:
            page.locator("#bGear").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#dlgSettings:not(.hide)")

            # First focusable inside settings modal is #tok; background siblings are aria-hidden
            state = page.evaluate(
                """() => ({
                    activeId: document.activeElement && document.activeElement.id,
                    headerHidden: document.querySelector(".amap > header").getAttribute("aria-hidden"),
                    mainHidden: document.querySelector(".amap > main").getAttribute("aria-hidden"),
                })"""
            )
            self.assertEqual(state["activeId"], "tok")
            self.assertEqual(state["headerHidden"], "true")
            self.assertEqual(state["mainHidden"], "true")

            # Shift+Tab from first wraps to last (#closeSettings)
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "closeSettings")

            # Tab from last wraps back to first (#tok)
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tok")

            # Change #bmode via keyboard
            page.locator("#bmode").focus()
            page.select_option("#bmode", "transition")
            self.assertEqual(page.locator("#bmode").input_value(), "transition")

            # Escape closes dialog, un-hides background, and restores focus to #bGear
            page.keyboard.press("Escape")
            page.wait_for_selector("#dlgSettings.hide", state="attached")
            after = page.evaluate(
                """() => ({
                    activeId: document.activeElement && document.activeElement.id,
                    headerHidden: document.querySelector(".amap > header").getAttribute("aria-hidden"),
                    mainHidden: document.querySelector(".amap > main").getAttribute("aria-hidden"),
                })"""
            )
            self.assertEqual(after["activeId"], "bGear")
            self.assertIsNone(after["headerHidden"])
            self.assertIsNone(after["mainHidden"])

            # Verify #dlgImport modal focus trap and Escape restoration in edit mode
            page.locator("#bEdit").click()
            page.wait_for_selector("#imp")
            page.locator("#imp").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#dlgImport:not(.hide)")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "fileIn")
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "closeImport")
            page.keyboard.press("Escape")
            page.wait_for_selector("#dlgImport.hide", state="attached")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "imp")
            # Edit mode should still be active (Escape closed only the modal)
            self.assertTrue(page.evaluate("() => window.amap.core.EDIT"))
        finally:
            ctx.close()

    def test_keyboard_floorplan_pan_zoom_lamps_rooms_and_sliders(self):
        ctx, page = self._open_map_page()
        try:
            # Pan, zoom, and reset #svg by keyboard
            page.locator("#svg").focus()
            vb0 = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            page.keyboard.press("ArrowRight")
            vb_right = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            self.assertGreater(vb_right["x"], vb0["x"])

            page.keyboard.press("+")
            vb_zoom = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            self.assertLess(vb_zoom["w"], vb_right["w"])

            page.keyboard.press("0")
            vb_reset = page.evaluate("() => Object.assign({}, window.amap.core.VB)")
            self.assertEqual(vb_reset["x"], vb0["x"])
            self.assertEqual(vb_reset["w"], vb0["w"])

            # Toggle lamp on #svg with Space (and keep focus on lamp)
            lamp_sel = '#gLamps g[data-light="light.living_room_lr1"]'
            page.locator(lamp_sel).focus()
            self.assertEqual(page.locator(lamp_sel).get_attribute("aria-pressed"), "true")
            page.keyboard.press("Space")
            page.wait_for_function(
                "() => document.querySelector('#gLamps g[data-light=\"light.living_room_lr1\"]').getAttribute('aria-pressed') === 'false'"
            )
            self.assertEqual(
                page.evaluate("() => document.activeElement && document.activeElement.getAttribute('data-light')"),
                "light.living_room_lr1",
            )

            # Open light sheet with 's', verify sliders & swatches & animation chips
            page.keyboard.press("s")
            page.wait_for_selector("#sheet.show")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "barB")
            self.assertEqual(page.locator("#barB").get_attribute("role"), "slider")
            self.assertEqual(page.locator("#barK").get_attribute("role"), "slider")
            self.assertEqual(page.locator("#barH").get_attribute("role"), "slider")
            self.assertEqual(page.locator("#barS").get_attribute("role"), "slider")
            self.assertEqual(page.evaluate("() => document.querySelector('#sheet .swatch').tagName"), "BUTTON")
            self.assertEqual(page.evaluate("() => document.querySelector('#sheet .achip').tagName"), "BUTTON")

            # Adjust brightness slider with keyboard (PageUp -> 10, End -> 100, ArrowLeft -> 95)
            page.keyboard.press("PageUp")
            self.assertEqual(page.locator("#barB").get_attribute("aria-valuenow"), "10")
            page.keyboard.press("End")
            self.assertEqual(page.locator("#barB").get_attribute("aria-valuenow"), "100")
            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.locator("#barB").get_attribute("aria-valuenow"), "95")

            # Escape closes sheet and returns focus to lamp on SVG
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#sheet').classList.contains('show')")
            self.assertEqual(
                page.evaluate("() => document.activeElement && document.activeElement.getAttribute('data-light')"),
                "light.living_room_lr1",
            )

            # Open room sheet via Enter on room polygon, adjust #barR, close with Escape
            room_sel = '#gRooms polygon[data-room="living_room"]'
            page.locator(room_sel).focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barR")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "barR")
            self.assertEqual(page.locator("#barR").get_attribute("role"), "slider")
            page.keyboard.press("Home")
            self.assertEqual(page.locator("#barR").get_attribute("aria-valuenow"), "0")
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.locator("#barR").get_attribute("aria-valuenow"), "5")
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#sheet').classList.contains('show')")
            self.assertEqual(
                page.evaluate("() => document.activeElement && document.activeElement.getAttribute('data-room')"),
                "living_room",
            )

            # Open light sheet via Enter on #tray button and verify focus returns to tray button
            tray_btn_sel = '#tray button.item[data-light="light.kitchen_ki1"]'
            page.locator(tray_btn_sel).focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barB")
            page.keyboard.press("Escape")
            page.wait_for_function("() => !document.querySelector('#sheet').classList.contains('show')")
            self.assertEqual(
                page.evaluate("() => document.activeElement && document.activeElement.tagName + ':' + document.activeElement.getAttribute('data-light')"),
                "BUTTON:light.kitchen_ki1",
            )
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
