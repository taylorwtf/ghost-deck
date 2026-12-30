"""Static Chrome 56 guards and Playwright tests for Apartment Map ES5 keyboard and focus manager."""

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

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


ALL_DEFAULT_LIGHTS = [
    ("light.living_room_lr1", "Living 1", ["hs", "color_temp"]),
    ("light.living_room_lr2", "Living 2", ["hs", "color_temp"]),
    ("light.living_room_lr3", "Living 3", ["hs", "color_temp"]),
    ("light.living_room_hue_lightstrip_plus_1", "Lightstrip", ["hs", "color_temp"]),
    ("light.kitchen_ki1", "Kitchen 1", ["color_temp"]),
    ("light.kitchen_ki2", "Kitchen 2", ["color_temp"]),
    ("light.kitchen_ki3", "Kitchen 3", ["brightness"]),
    ("light.kitchen_ki4", "Kitchen 4", ["brightness"]),
    ("light.office_office_1", "Office 1", ["hs", "color_temp"]),
    ("light.office_office_2", "Office 2", ["hs", "color_temp"]),
    ("light.office_office_3", "Office 3", ["brightness"]),
    ("light.office_office_4", "Office 4", ["brightness"]),
    ("light.bedroom_be1", "Bed 1", ["hs", "color_temp"]),
    ("light.bedroom_be2", "Bed 2", ["color_temp"]),
    ("light.bedroom_be3", "Bed 3", ["brightness"]),
    ("light.bedroom_be4", "Bed 4", ["brightness"]),
    ("light.hallway_hall", "Hall", ["brightness"]),
]


class _MockHAServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset()

    def reset(self):
        with self.lock:
            self.service_calls = []
            self.states = {}
            for eid, name, modes in ALL_DEFAULT_LIGHTS:
                attrs = {
                    "friendly_name": name,
                    "brightness": 153,
                    "supported_color_modes": list(modes),
                }
                if "hs" in modes:
                    attrs["hs_color"] = [180, 50]
                if "color_temp" in modes:
                    attrs["color_temp_kelvin"] = 3500
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "on",
                    "attributes": attrs,
                }

    def set_entity_state(self, eid, state):
        with self.lock:
            if eid in self.states:
                self.states[eid]["state"] = state

    def clear_calls(self):
        with self.lock:
            self.service_calls = []

    def get_calls(self):
        with self.lock:
            return copy.deepcopy(self.service_calls)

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
                with store.lock:
                    store.service_calls.append({"path": self.path, "data": data})
                    eid = data.get("entity_id")
                    if eid in store.states and store.states[eid]["state"] != "unavailable":
                        if self.path.endswith("/turn_off"):
                            store.states[eid]["state"] = "off"
                            store.states[eid]["attributes"].pop("brightness", None)
                        elif self.path.endswith("/turn_on"):
                            store.states[eid]["state"] = "on"
                            if "brightness" in data:
                                store.states[eid]["attributes"]["brightness"] = data["brightness"]
                            if "kelvin" in data:
                                store.states[eid]["attributes"]["color_temp_kelvin"] = data["kelvin"]
                            if "hs_color" in data:
                                store.states[eid]["attributes"]["hs_color"] = data["hs_color"]
                self._send_json(200, [])

        return Handler


class TestAmapKeyboardFocusStaticGuards(unittest.TestCase):
    def test_chrome56_es5_and_focus_css_guards(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        html_path = os.path.join(DECK_DIR, "map_es56.html")

        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            js = f.read()
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        # Verify focus CSS selectors in both map_es56.html and amap_es56.js
        for label, src in (("map_es56.html", html), ("amap_es56.js", js)):
            self.assertIn(".amap .item:focus", src, f"Missing .item:focus in {label}")
            self.assertIn(".amap g.lamp:focus", src, f"Missing g.lamp:focus in {label}")
            self.assertIn(".amap polygon.room:focus", src, f"Missing polygon.room:focus in {label}")
            self.assertNotIn(":focus-visible", src, f":focus-visible banned for Chrome 56 in {label}")

        # Verify shared ES5 focus helpers use var/function only (no let/const/arrow/template literals)
        m = re.search(r"_isFocusableControl\(el\)\s*\{.*?\n  _recordSheetOpener\(", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected _isFocusableControl/_focusEl/_getSheetFocusables/_focusFirstInSheet/_trapSheetTab block")
        helper_block = m.group(0)
        self.assertIn("_getSheetFocusables(s)", helper_block)
        self.assertIn("_trapSheetTab(ev, s)", helper_block)
        self.assertNotRegex(helper_block, r"\b(let|const|async|await)\b")
        self.assertNotIn("=>", helper_block)
        self.assertNotIn("`", helper_block)
        self.assertNotIn("?.", helper_block)

        # Verify #sheet dialog ARIA markup and dynamic aria-labelledby wiring
        self.assertIn('<div id="sheet" role="dialog" aria-modal="true" aria-hidden="true" tabindex="-1"></div>', js)
        self.assertIn('<b id="sheetTitle">', js)
        self.assertIn('s.setAttribute("aria-labelledby", "sheetTitle");', js)
        self.assertNotIn('setAttribute("inert"', js)
        self.assertNotIn(".inert =", js)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapKeyboardFocusManagerBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_kb_focus_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_KB_FOCUS\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-kb-focus"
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

    def _open_map(self, width=1280, height=800):
        context = self.browser.new_context(viewport={"width": width, "height": height})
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
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_selector(".amap header #bHome")
        page.wait_for_function("() => Object.keys(window.amap.core.states || {}).length > 0")
        return context, page, console_errors, page_errors

    def test_tray_svg_lamps_and_rooms_tabbable_and_operable(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            counts = page.evaluate(
                """() => {
                    const trayItems = Array.from(document.querySelectorAll('#tray .item[data-light]'));
                    const svgLamps = Array.from(document.querySelectorAll('#svg g.lamp[data-light]'));
                    const svgRooms = Array.from(document.querySelectorAll('#svg polygon.room[data-room]'));
                    return {
                        trayTotal: trayItems.length,
                        trayTabbable: trayItems.filter(el => el.getAttribute('tabindex') === '0').length,
                        lampTotal: svgLamps.length,
                        lampTabbable: svgLamps.filter(el => el.getAttribute('tabindex') === '0').length,
                        roomTotal: svgRooms.length,
                        roomTabbable: svgRooms.filter(el => el.getAttribute('tabindex') === '0').length,
                    };
                }"""
            )
            self.assertEqual(counts["trayTotal"], 17)
            self.assertEqual(counts["trayTabbable"], 17)
            self.assertEqual(counts["lampTotal"], 17)
            self.assertEqual(counts["lampTabbable"], 17)
            self.assertEqual(counts["roomTotal"], 8)
            self.assertEqual(counts["roomTabbable"], 8)

            # 1) Live tray item -> Enter opens light sheet, moves focus into #sheet, Escape returns focus to tray item
            page.evaluate("() => document.querySelector('#tray .item[data-light=\"light.living_room_lr1\"]').focus()")
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barB")
            opened = page.evaluate(
                """() => ({
                    sheetE: window.amap.core.sheetE,
                    activeId: document.activeElement && document.activeElement.id,
                    inSheet: document.getElementById('sheet').contains(document.activeElement),
                })"""
            )
            self.assertEqual(opened["sheetE"], "light.living_room_lr1")
            self.assertTrue(opened["inSheet"])
            self.assertEqual(opened["activeId"], "barB")

            page.keyboard.press("Escape")
            after_close = page.evaluate(
                """() => {
                    const s = document.getElementById('sheet');
                    const hiddenCtrl = Array.from(s.querySelectorAll('.bar, .swatch, .achip, button[data-act]'));
                    return {
                        shown: s.classList.contains('show'),
                        activeLight: document.activeElement && document.activeElement.dataset && document.activeElement.dataset.light,
                        activeInTray: document.getElementById('tray').contains(document.activeElement),
                        allNegTab: hiddenCtrl.every(el => el.getAttribute('tabindex') === '-1'),
                    };
                }"""
            )
            self.assertFalse(after_close["shown"])
            self.assertTrue(after_close["activeInTray"])
            self.assertEqual(after_close["activeLight"], "light.living_room_lr1")
            self.assertTrue(after_close["allNegTab"])

            # 2) Live tray item -> Space opens light sheet without scrolling #tray, Close button restores focus
            page.evaluate("() => { document.getElementById('tray').scrollTop = 0; document.querySelector('#tray .item[data-light=\"light.living_room_lr2\"]').focus(); }")
            page.keyboard.press("Space")
            page.wait_for_selector("#sheet.show button[data-act='close']")
            tray_scroll = page.evaluate("() => document.getElementById('tray').scrollTop")
            self.assertEqual(tray_scroll, 0)
            page.evaluate("() => document.querySelector('#sheet button[data-act=\"close\"]').focus()")
            page.keyboard.press("Enter")
            restored_tray = page.evaluate(
                "() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.light"
            )
            self.assertEqual(restored_tray, "light.living_room_lr2")

            # 3) SVG lamp -> Enter & Space open light sheet and Escape returns focus to SVG lamp
            for key in ("Enter", "Space"):
                page.evaluate("() => document.querySelector('#svg g.lamp[data-light=\"light.office_office_1\"]').focus()")
                page.keyboard.press(key)
                page.wait_for_selector("#sheet.show #barB")
                self.assertEqual(page.evaluate("() => window.amap.core.sheetE"), "light.office_office_1")
                self.assertTrue(page.evaluate("() => document.getElementById('sheet').contains(document.activeElement)"))
                page.keyboard.press("Escape")
                restored_svg_lamp = page.evaluate(
                    """() => ({
                        tag: document.activeElement && document.activeElement.tagName.toLowerCase(),
                        light: document.activeElement && document.activeElement.getAttribute('data-light'),
                    })"""
                )
                self.assertEqual(restored_svg_lamp["tag"], "g")
                self.assertEqual(restored_svg_lamp["light"], "light.office_office_1")

            # 4) SVG room -> Enter & Space open room sheet, focus moves to #barR, Escape returns focus to polygon.room
            for key in ("Enter", "Space"):
                page.evaluate("() => document.querySelector('#svg polygon.room[data-room=\"kitchen\"]').focus()")
                page.keyboard.press(key)
                page.wait_for_selector("#sheet.show #barR")
                self.assertEqual(page.evaluate("() => window.amap.core.sheetRoom"), "kitchen")
                self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "barR")
                page.keyboard.press("Escape")
                restored_svg_room = page.evaluate(
                    """() => ({
                        tag: document.activeElement && document.activeElement.tagName.toLowerCase(),
                        room: document.activeElement && document.activeElement.getAttribute('data-room'),
                    })"""
                )
                self.assertEqual(restored_svg_room["tag"], "polygon")
                self.assertEqual(restored_svg_room["room"], "kitchen")

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_sheet_sliders_swatches_anim_chips_and_room_slider(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # Open color-capable lamp sheet
            page.evaluate("() => document.querySelector('#tray .item[data-light=\"light.living_room_lr1\"]').focus()")
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barS")

            ctrl_counts = page.evaluate(
                """() => {
                    const s = document.getElementById('sheet');
                    const bars = ['#barB', '#barK', '#barH', '#barS'].map(sel => s.querySelector(sel));
                    const swatches = Array.from(s.querySelectorAll('.swatch'));
                    const visibleChips = Array.from(s.querySelectorAll('.achip:not(.hide)'));
                    return {
                        barsOk: bars.every(b => b && b.getAttribute('tabindex') === '0'),
                        swatchCount: swatches.length,
                        swatchesTabbable: swatches.filter(w => w.getAttribute('tabindex') === '0').length,
                        visibleChipCount: visibleChips.length,
                        visibleChipsTabbable: visibleChips.filter(c => c.getAttribute('tabindex') === '0').length,
                    };
                }"""
            )
            self.assertTrue(ctrl_counts["barsOk"])
            self.assertEqual(ctrl_counts["swatchCount"], 14)
            self.assertEqual(ctrl_counts["swatchesTabbable"], 14)
            self.assertGreater(ctrl_counts["visibleChipCount"], 0)
            self.assertEqual(ctrl_counts["visibleChipsTabbable"], ctrl_counts["visibleChipCount"])

            # Operate #barB with ArrowRight, PageUp, Home, End
            self.mock_ha_store.clear_calls()
            page.evaluate("() => document.getElementById('barB').focus()")
            page.keyboard.press("ArrowRight")
            page.keyboard.press("PageUp")
            page.keyboard.press("End")
            page.keyboard.press("Home")
            page.wait_for_timeout(120)
            calls_b = self.mock_ha_store.get_calls()
            self.assertTrue(any(c["path"].endswith("/turn_on") and c["data"].get("brightness") == 255 for c in calls_b))
            self.assertTrue(any(c["path"].endswith("/turn_off") for c in calls_b))

            # Turn back on via ArrowRight on #barB, then test #barK
            page.keyboard.press("PageUp")
            page.wait_for_timeout(80)
            self.mock_ha_store.clear_calls()
            page.evaluate("() => document.getElementById('barK').focus()")
            page.keyboard.press("ArrowRight")
            page.keyboard.press("End")
            page.wait_for_timeout(100)
            calls_k = self.mock_ha_store.get_calls()
            self.assertTrue(any("kelvin" in c["data"] for c in calls_k), f"Expected kelvin call, got: {calls_k}")

            # Operate #barH and #barS
            self.mock_ha_store.clear_calls()
            page.evaluate("() => document.getElementById('barH').focus()")
            page.keyboard.press("PageUp")
            page.evaluate("() => document.getElementById('barS').focus()")
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(100)
            calls_hs = self.mock_ha_store.get_calls()
            self.assertTrue(any("hs_color" in c["data"] for c in calls_hs), f"Expected hs_color call, got: {calls_hs}")

            # Activate .swatch via Enter and Space
            self.mock_ha_store.clear_calls()
            page.evaluate("() => document.querySelectorAll('#sheet .swatch')[0].focus()")
            page.keyboard.press("Enter")
            page.evaluate("() => document.querySelectorAll('#sheet .swatch')[1].focus()")
            page.keyboard.press("Space")
            page.wait_for_timeout(100)
            calls_sw = self.mock_ha_store.get_calls()
            self.assertGreaterEqual(len([c for c in calls_sw if "hs_color" in c["data"]]), 2)

            # Activate .achip via Enter, then stop via Space on .achip.stop without losing focus to BODY
            page.evaluate("() => document.querySelector('#sheet .achip:not(.stop)').focus()")
            page.keyboard.press("Enter")
            page.wait_for_function("() => !document.querySelector('#sheet .achip.stop').classList.contains('hide')")
            page.evaluate("() => document.querySelector('#sheet .achip.stop').focus()")
            page.keyboard.press("Space")
            page.wait_for_function("() => document.querySelector('#sheet .achip.stop').classList.contains('hide')")
            active_after_stop = page.evaluate("() => document.activeElement && document.activeElement.tagName")
            self.assertNotEqual(active_after_stop, "BODY")

            page.keyboard.press("Escape")

            # Room sheet #barR keyboard operability
            page.evaluate("() => document.querySelector('#svg polygon.room[data-room=\"kitchen\"]').focus()")
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barR")
            for key, expected_pct in (
                ("End", "100%"),
                ("PageDown", "90%"),
                ("ArrowLeft", "85%"),
                ("ArrowUp", "90%"),
                ("Home", "0%"),
            ):
                self.mock_ha_store.clear_calls()
                page.keyboard.press(key)
                if expected_pct == "0%":
                    page.wait_for_function("() => document.getElementById('pR').textContent === '0%' || document.getElementById('pR').textContent === '\\u2014'")
                else:
                    page.wait_for_function(f"() => document.getElementById('pR').textContent === '{expected_pct}'")
                # Wait for all 4 kitchen lamp service calls to finish so syncSheet does not overwrite fill mid-step
                for _ in range(40):
                    if len(self.mock_ha_store.get_calls()) >= 4:
                        break
                    page.wait_for_timeout(25)
                calls_step = self.mock_ha_store.get_calls()
                if expected_pct == "0%":
                    self.assertTrue(any(c["path"].endswith("/turn_off") for c in calls_step), f"Expected turn_off for {key}, got {calls_step}")
                else:
                    self.assertTrue(any(c["path"].endswith("/turn_on") for c in calls_step), f"Expected turn_on for {key}, got {calls_step}")
                page.wait_for_timeout(40)

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_unreachable_lamp_blocks_disabled_keyboard_inputs_keeps_close_and_stop(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # Start an animation on lr1 while reachable so Stop chip is visible, then mark lr1 unavailable
            page.evaluate("() => window.amap.core.startAnim('light.living_room_lr1', 'ember')")
            self.mock_ha_store.set_entity_state("light.living_room_lr1", "unavailable")
            page.evaluate(
                """() => {
                    window.amap.core.states['light.living_room_lr1'].state = 'unavailable';
                    window.amap.core.paintDynamic();
                    document.querySelector('#tray .item[data-light=\"light.living_room_lr1\"]').focus();
                }"""
            )
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show button[data-act='close']")

            # Initial focus should land on Close (first enabled control)
            first_act = page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act")
            self.assertEqual(first_act, "close")

            # Try keyboard adjustments on disabled sliders, swatch, and non-stop anim chip -> zero HA calls
            self.mock_ha_store.clear_calls()
            for sel, key in (
                ("#barB", "End"),
                ("#barK", "ArrowRight"),
                ("#barH", "PageUp"),
                ("#barS", "End"),
                (".swatch", "Enter"),
                (".achip:not(.stop)", "Space"),
            ):
                page.evaluate(f"() => document.querySelector('#sheet {sel}').focus()")
                page.keyboard.press(key)
            page.wait_for_timeout(120)
            self.assertEqual(self.mock_ha_store.get_calls(), [])

            # Stop chip remains operable via keyboard
            has_anim_before = page.evaluate("() => window.amap.core.anims.has('light.living_room_lr1')")
            self.assertTrue(has_anim_before)
            page.evaluate("() => document.querySelector('#sheet .achip.stop').focus()")
            page.keyboard.press("Enter")
            has_anim_after = page.evaluate("() => window.amap.core.anims.has('light.living_room_lr1')")
            self.assertFalse(has_anim_after)

            # Close button remains operable via Enter
            page.evaluate("() => document.querySelector('#sheet button[data-act=\"close\"]').focus()")
            page.keyboard.press("Enter")
            self.assertFalse(page.evaluate("() => document.getElementById('sheet').classList.contains('show')"))

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_edit_mode_transitions_never_drop_focus_to_body(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # 1) #bEdit -> Enter -> focus moves to #bDone
            page.evaluate("() => document.getElementById('bEdit').focus()")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "bDone")

            # 2) SVG room select in edit mode -> Enter -> selects room & keeps focus on room polygon
            page.evaluate("() => document.querySelector('#svg polygon.room[data-room=\"kitchen\"]').focus()")
            page.keyboard.press("Enter")
            room_sel = page.evaluate(
                """() => ({
                    selected: window.amap.core.selected,
                    tag: document.activeElement && document.activeElement.tagName.toLowerCase(),
                    room: document.activeElement && document.activeElement.getAttribute('data-room'),
                })"""
            )
            self.assertEqual(room_sel["selected"], "kitchen")
            self.assertEqual(room_sel["tag"], "polygon")
            self.assertEqual(room_sel["room"], "kitchen")

            # 3) button[data-del] -> Enter -> focus moves to surviving button[data-del] (not BODY)
            page.evaluate("() => document.querySelector('#tray button[data-del]').focus()")
            page.keyboard.press("Enter")
            after_del = page.evaluate(
                """() => ({
                    tag: document.activeElement && document.activeElement.tagName,
                    hasDel: document.activeElement && document.activeElement.hasAttribute('data-del'),
                })"""
            )
            self.assertNotEqual(after_del["tag"], "BODY")
            self.assertTrue(after_del["hasDel"])

            # 4) button[data-rm] -> Enter -> focus moves to surviving button[data-rm] (not BODY)
            page.evaluate("() => document.querySelector('#tray button[data-rm]').focus()")
            page.keyboard.press("Enter")
            after_rm = page.evaluate(
                """() => ({
                    tag: document.activeElement && document.activeElement.tagName,
                    hasRm: document.activeElement && document.activeElement.hasAttribute('data-rm'),
                })"""
            )
            self.assertNotEqual(after_rm["tag"], "BODY")
            self.assertTrue(after_rm["hasRm"])

            # 5) #bUndo -> Enter until final undo hides #bUndo -> focus moves to #bDone (not BODY)
            page.evaluate("() => document.getElementById('bUndo').focus()")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "bUndo")
            page.keyboard.press("Enter")
            after_final_undo = page.evaluate(
                """() => ({
                    undoHidden: document.getElementById('bUndo').classList.contains('hide'),
                    activeId: document.activeElement && document.activeElement.id,
                    tag: document.activeElement && document.activeElement.tagName,
                })"""
            )
            self.assertTrue(after_final_undo["undoHidden"])
            self.assertNotEqual(after_final_undo["tag"], "BODY")
            self.assertEqual(after_final_undo["activeId"], "bDone")

            # 6) #bDone -> Enter -> focus returns to #bEdit (not BODY)
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "bEdit")

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_sheet_dialog_aria_and_tab_trap_across_viewports(self):
        for width, height in ((1280, 800), (960, 600)):
            with self.subTest(viewport=f"{width}x{height}"):
                self.mock_ha_store.reset()
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    # Initial closed #sheet dialog ARIA attributes
                    init_aria = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            return {
                                role: s.getAttribute('role'),
                                modal: s.getAttribute('aria-modal'),
                                hidden: s.getAttribute('aria-hidden'),
                                tabindex: s.getAttribute('tabindex'),
                            };
                        }"""
                    )
                    self.assertEqual(init_aria["role"], "dialog")
                    self.assertEqual(init_aria["modal"], "true")
                    self.assertEqual(init_aria["hidden"], "true")
                    self.assertEqual(init_aria["tabindex"], "-1")

                    # 1) Light sheet: dialog ARIA, dynamic title, forward/backward Tab wrap, stray recapture, Escape restore
                    opener_sel = (
                        '#tray .item[data-light="light.living_room_lr1"]'
                        if width > 1100
                        else '#svg g.lamp[data-light="light.living_room_lr1"]'
                    )
                    page.evaluate(f"() => document.querySelector({json.dumps(opener_sel)}).focus()")
                    page.keyboard.press("Enter")
                    page.wait_for_selector("#sheet.show #barB")

                    light_aria = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            const title = document.getElementById('sheetTitle');
                            return {
                                role: s.getAttribute('role'),
                                modal: s.getAttribute('aria-modal'),
                                hidden: s.getAttribute('aria-hidden'),
                                labelledby: s.getAttribute('aria-labelledby'),
                                tabindex: s.getAttribute('tabindex'),
                                titleText: title ? title.textContent : null,
                                titleInSheet: !!(title && s.contains(title)),
                            };
                        }"""
                    )
                    self.assertEqual(light_aria["role"], "dialog")
                    self.assertEqual(light_aria["modal"], "true")
                    self.assertEqual(light_aria["hidden"], "false")
                    self.assertEqual(light_aria["labelledby"], "sheetTitle")
                    self.assertEqual(light_aria["tabindex"], "-1")
                    self.assertEqual(light_aria["titleText"], "Living 1")
                    self.assertTrue(light_aria["titleInSheet"])

                    # Collect expected focusable count inside light sheet and walk forward + wrap
                    focusable_count = page.evaluate(
                        "() => window.amap.core._getSheetFocusables(document.getElementById('sheet')).length"
                    )
                    self.assertGreater(focusable_count, 5)
                    self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "barB")

                    for step in range(focusable_count):
                        page.keyboard.press("Tab")
                        in_sheet = page.evaluate("() => document.getElementById('sheet').contains(document.activeElement)")
                        self.assertTrue(in_sheet, f"Forward Tab escaped #sheet on step {step} at {width}x{height}")

                    # After exactly focusable_count forward Tabs from index 0, focus wraps back to #barB
                    self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "barB")

                    # Backward Shift+Tab from first control wraps to last focusable control in #sheet
                    page.keyboard.press("Shift+Tab")
                    wrapped_back = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            const list = window.amap.core._getSheetFocusables(s);
                            return {
                                inSheet: s.contains(document.activeElement),
                                isLast: document.activeElement === list[list.length - 1],
                            };
                        }"""
                    )
                    self.assertTrue(wrapped_back["inSheet"])
                    self.assertTrue(wrapped_back["isLast"])

                    # Stray-focus recapture: focus #bHome outside #sheet -> Tab pulls to first, Shift+Tab pulls to last
                    page.evaluate("() => document.getElementById('bHome').focus()")
                    self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "bHome")
                    page.keyboard.press("Tab")
                    self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "barB")

                    page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
                    page.keyboard.press("Shift+Tab")
                    recaptured_last = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            const list = window.amap.core._getSheetFocusables(s);
                            return document.activeElement === list[list.length - 1];
                        }"""
                    )
                    self.assertTrue(recaptured_last)

                    # Escape restores _sheetOpener even when focus was moved outside #sheet (e.g. pointer click)
                    page.evaluate("() => document.getElementById('bHome').focus()")
                    page.keyboard.press("Escape")
                    after_esc = page.evaluate(
                        """(sel) => ({
                            shown: document.getElementById('sheet').classList.contains('show'),
                            matchesOpener: document.activeElement === document.querySelector(sel),
                            activeLight: document.activeElement && document.activeElement.getAttribute('data-light'),
                        })""",
                        opener_sel,
                    )
                    self.assertFalse(after_esc["shown"])
                    self.assertTrue(after_esc["matchesOpener"])
                    self.assertEqual(after_esc["activeLight"], "light.living_room_lr1")

                    # 2) Room sheet: dialog ARIA, dynamic title, forward/backward Tab wrap, Escape restore from stray focus
                    page.evaluate("() => document.querySelector('#svg polygon.room[data-room=\"kitchen\"]').focus()")
                    page.keyboard.press("Enter")
                    page.wait_for_selector("#sheet.show #barR")

                    room_aria = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            const title = document.getElementById('sheetTitle');
                            return {
                                role: s.getAttribute('role'),
                                modal: s.getAttribute('aria-modal'),
                                hidden: s.getAttribute('aria-hidden'),
                                labelledby: s.getAttribute('aria-labelledby'),
                                titleText: title ? title.textContent : null,
                                activeId: document.activeElement && document.activeElement.id,
                            };
                        }"""
                    )
                    self.assertEqual(room_aria["role"], "dialog")
                    self.assertEqual(room_aria["modal"], "true")
                    self.assertEqual(room_aria["hidden"], "false")
                    self.assertEqual(room_aria["labelledby"], "sheetTitle")
                    self.assertEqual(room_aria["titleText"], "Kitchen")
                    self.assertEqual(room_aria["activeId"], "barR")

                    # Shift+Tab from #barR wraps to Close button; Tab from Close wraps back to #barR
                    page.keyboard.press("Shift+Tab")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act"),
                        "close",
                    )
                    page.keyboard.press("Tab")
                    self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "barR")

                    # Empty-sheet fallback: if #sheet has no focusable controls, Tab focuses #sheet itself (tabindex="-1")
                    page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            s.innerHTML = '<div class="hd"><b id="sheetTitle">Empty</b></div>';
                            if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
                        }"""
                    )
                    page.keyboard.press("Tab")
                    self.assertEqual(page.evaluate("() => document.activeElement && document.activeElement.id"), "sheet")

                    # Escape from stray focus outside room sheet restores SVG polygon.room opener
                    page.evaluate("() => document.getElementById('bHome').focus()")
                    page.keyboard.press("Escape")
                    restored_room = page.evaluate(
                        """() => ({
                            shown: document.getElementById('sheet').classList.contains('show'),
                            tag: document.activeElement && document.activeElement.tagName.toLowerCase(),
                            room: document.activeElement && document.activeElement.getAttribute('data-room'),
                        })"""
                    )
                    self.assertFalse(restored_room["shown"])
                    self.assertEqual(restored_room["tag"], "polygon")
                    self.assertEqual(restored_room["room"], "kitchen")

                    self.assertEqual(page_errors, [])
                    self.assertEqual(console_errors, [])
                finally:
                    context.close()

    def test_unreachable_lamp_tab_trap_filters_disabled_controls_across_viewports(self):
        for width, height in ((1280, 800), (960, 600)):
            with self.subTest(viewport=f"{width}x{height}"):
                self.mock_ha_store.reset()
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    # Start an animation so Stop chip is visible, then mark lamp unavailable
                    opener_sel = (
                        '#tray .item[data-light="light.living_room_lr1"]'
                        if width > 1100
                        else '#svg g.lamp[data-light="light.living_room_lr1"]'
                    )
                    page.evaluate("() => window.amap.core.startAnim('light.living_room_lr1', 'ember')")
                    self.mock_ha_store.set_entity_state("light.living_room_lr1", "unavailable")
                    page.evaluate(
                        """(sel) => {
                            window.amap.core.states['light.living_room_lr1'].state = 'unavailable';
                            window.amap.core.paintDynamic();
                            document.querySelector(sel).focus();
                        }""",
                        opener_sel,
                    )
                    page.keyboard.press("Enter")
                    page.wait_for_selector("#sheet.show button[data-act='close']")

                    # Only Close and Stop should be in _getSheetFocusables
                    focusable_summary = page.evaluate(
                        """() => {
                            const list = window.amap.core._getSheetFocusables(document.getElementById('sheet'));
                            return list.map(el => el.dataset.act || el.dataset.anim || el.id || el.tagName);
                        }"""
                    )
                    self.assertEqual(focusable_summary, ["close", "stop"])
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act"),
                        "close",
                    )

                    # Tab cycles Close -> Stop -> Close; Shift+Tab cycles Close -> Stop
                    page.keyboard.press("Tab")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.anim"),
                        "stop",
                    )
                    page.keyboard.press("Tab")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act"),
                        "close",
                    )
                    page.keyboard.press("Shift+Tab")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.anim"),
                        "stop",
                    )

                    # Stop animation -> Stop hides -> focus moves to Close -> Tab & Shift+Tab stay on Close
                    page.keyboard.press("Enter")
                    page.wait_for_function("() => document.querySelector('#sheet .achip.stop').classList.contains('hide')")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act"),
                        "close",
                    )
                    page.keyboard.press("Tab")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act"),
                        "close",
                    )
                    page.keyboard.press("Shift+Tab")
                    self.assertEqual(
                        page.evaluate("() => document.activeElement && document.activeElement.dataset && document.activeElement.dataset.act"),
                        "close",
                    )

                    # Escape closes sheet and restores opener focus
                    page.keyboard.press("Escape")
                    restored = page.evaluate(
                        """(sel) => ({
                            shown: document.getElementById('sheet').classList.contains('show'),
                            matchesOpener: document.activeElement === document.querySelector(sel),
                            activeLight: document.activeElement && document.activeElement.getAttribute('data-light'),
                        })""",
                        opener_sel,
                    )
                    self.assertFalse(restored["shown"])
                    self.assertTrue(restored["matchesOpener"])
                    self.assertEqual(restored["activeLight"], "light.living_room_lr1")

                    self.assertEqual(page_errors, [])
                    self.assertEqual(console_errors, [])
                finally:
                    context.close()


if __name__ == "__main__":
    unittest.main()
