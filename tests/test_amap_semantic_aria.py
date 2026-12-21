"""Static Chrome 56 guards and Playwright ARIA/keyboard tests for AMap controls."""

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


class _RecordingHAHandler(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        states = [
            {
                "entity_id": "light.living_room_lr1",
                "state": "on",
                "attributes": {
                    "friendly_name": "Living 1",
                    "brightness": 128,  # 50%
                    "supported_color_modes": ["hs", "color_temp"],
                    "hs_color": [200, 50],
                    "color_temp_kelvin": 3500,
                },
            },
            {
                "entity_id": "light.kitchen_ki1",
                "state": "off",
                "attributes": {
                    "friendly_name": "Kitchen 1",
                    "supported_color_modes": ["brightness"],
                },
            },
        ]
        if self.path == "/api/states":
            raw = json.dumps(states).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path.startswith("/api/states/"):
            eid = self.path[len("/api/states/"):]
            match = next((s for s in states if s["entity_id"] == eid), {"entity_id": eid, "state": "off", "attributes": {}})
            raw = json.dumps(match).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            data = json.loads(body)
        except Exception:
            data = {}
        self.__class__.calls.append((self.path, data))
        raw = b"[]"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestAmapSemanticAriaStaticGuards(unittest.TestCase):
    def test_chrome56_syntax_and_no_focus_visible(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = f.read()

        self.assertNotIn(":focus-visible", js)
        self.assertNotIn(":focus-visible", html)

        # Verify deck/amap_es56.js parses cleanly under Node.js
        proc = subprocess.run(
            ["node", "--check", os.path.join(DECK_DIR, "amap_es56.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        # Verify inline script in deck/map_es56.html parses cleanly
        m = re.search(r"<script>(.*)</script>", html, re.DOTALL)
        self.assertIsNotNone(m)
        proc2 = subprocess.run(
            ["node", "-e", "new Function(require('fs').readFileSync(0,'utf8'))"],
            input=m.group(1),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc2.returncode, 0, f"map_es56.html script syntax error: {proc2.stderr}")

    def test_required_aria_attributes_present_in_source(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = f.read()

        for snippet in (
            'id="bUndo"',
            'aria-label="Undo"',
            'id="bGear"',
            'aria-label="Settings"',
            'id="bHome"',
            'aria-label="Home"',
            'id="toast" role="status" aria-live="polite"',
            'id="sheet" role="region" aria-label="Fixture controls"',
            '<label for="tok">',
            '<label for="origin">',
            '<label for="bmode">',
            '<label for="fileIn">',
            '<label for="jsonIn">',
        ):
            self.assertIn(snippet, js, f"Missing expected snippet in amap_es56.js: {snippet}")

        for snippet in (
            'ov.setAttribute("role", "dialog")',
            'ov.setAttribute("aria-modal", "true")',
            'ov.setAttribute("aria-labelledby", "deckAuthTitle")',
            '<label for="deckAuthInput"',
            'id="deckAuthErr" role="alert" aria-live="assertive"',
        ):
            self.assertIn(snippet, html, f"Missing expected snippet in map_es56.html: {snippet}")


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapSemanticAriaBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_aria_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-semantic-aria"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHAHandler)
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
        _RecordingHAHandler.calls = []

    def _open_map_page(self, authenticated=True):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        console_errors = []
        page_errors = []
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        if authenticated:
            page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded")
            page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
            page.wait_for_selector("#tray button.item")
        else:
            page.goto(f"{self.base_url}/map/", wait_until="domcontentloaded")
            page.wait_for_function("() => typeof window.showDeckAuthPrompt === 'function'")
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay")
        return context, page, console_errors, page_errors

    def test_tray_icons_regions_and_dialogs_semantics(self):
        context, page, console_errors, page_errors = self._open_map_page(authenticated=True)
        try:
            audit = page.evaluate(
                """() => {
                    const trayItems = Array.from(document.querySelectorAll('#tray .item'));
                    const itemReport = trayItems.map((el) => {
                        el.focus();
                        const cs = getComputedStyle(el);
                        return {
                            tag: el.tagName,
                            type: el.getAttribute('type'),
                            ariaLabel: el.getAttribute('aria-label'),
                            focused: document.activeElement === el,
                            outlineStyle: cs.outlineStyle,
                            outlineWidth: cs.outlineWidth,
                            outlineOffset: cs.outlineOffset,
                        };
                    });
                    const iconLabels = {
                        bUndo: document.getElementById('bUndo').getAttribute('aria-label'),
                        bGear: document.getElementById('bGear').getAttribute('aria-label'),
                        bHome: document.getElementById('bHome').getAttribute('aria-label'),
                    };
                    const toast = document.getElementById('toast');
                    const sheet = document.getElementById('sheet');
                    const labelCheck = {};
                    for (const id of ['tok', 'origin', 'bmode', 'fileIn', 'jsonIn']) {
                        const input = document.getElementById(id);
                        const lbl = document.querySelector(`label[for="${id}"]`);
                        labelCheck[id] = {
                            hasInput: Boolean(input),
                            hasLabel: Boolean(lbl),
                            labelText: lbl ? lbl.textContent.trim() : '',
                            labelsCount: input && input.labels ? input.labels.length : 0,
                        };
                    }
                    return {
                        trayCount: trayItems.length,
                        itemReport,
                        iconLabels,
                        toastRole: toast.getAttribute('role'),
                        toastLive: toast.getAttribute('aria-live'),
                        sheetRole: sheet.getAttribute('role'),
                        sheetLabel: sheet.getAttribute('aria-label'),
                        labelCheck,
                    };
                }"""
            )
            self.assertGreater(audit["trayCount"], 0)
            for item in audit["itemReport"]:
                self.assertEqual(item["tag"], "BUTTON")
                self.assertEqual(item["type"], "button")
                self.assertTrue(item["ariaLabel"])
                self.assertTrue(item["focused"])
                self.assertEqual(item["outlineStyle"], "solid")
                self.assertEqual(item["outlineWidth"], "2px")
                self.assertEqual(item["outlineOffset"], "-2px")

            self.assertEqual(audit["iconLabels"], {"bUndo": "Undo", "bGear": "Settings", "bHome": "Home"})
            self.assertEqual(audit["toastRole"], "status")
            self.assertEqual(audit["toastLive"], "polite")
            self.assertEqual(audit["sheetRole"], "region")
            self.assertEqual(audit["sheetLabel"], "Fixture controls")

            for fid in ("tok", "origin", "bmode", "fileIn", "jsonIn"):
                info = audit["labelCheck"][fid]
                self.assertTrue(info["hasInput"], f"Missing #{fid}")
                self.assertTrue(info["hasLabel"], f"Missing <label for='{fid}'>")
                self.assertTrue(info["labelText"], f"Empty label for #{fid}")
                self.assertGreaterEqual(info["labelsCount"], 1, f"Input #{fid} not associated with label")

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_keyboard_tray_activation_sheet_slider_swatches_and_pointer_drag(self):
        context, page, console_errors, page_errors = self._open_map_page(authenticated=True)
        try:
            # Focus first tray item for Living 1 and press Enter to open #sheet
            item = page.locator("#tray button.item[data-light='light.living_room_lr1']")
            item.focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barB")

            # Verify slider, swatch, and achip semantics
            sheet_audit = page.evaluate(
                """() => {
                    const bars = Array.from(document.querySelectorAll('#sheet .bar')).map((el) => ({
                        id: el.id,
                        tabindex: el.getAttribute('tabindex'),
                        role: el.getAttribute('role'),
                        ariaLabel: el.getAttribute('aria-label'),
                        min: el.getAttribute('aria-valuemin'),
                        max: el.getAttribute('aria-valuemax'),
                        now: el.getAttribute('aria-valuenow'),
                    }));
                    const swatches = Array.from(document.querySelectorAll('#sheet .swatch')).map((el) => ({
                        tag: el.tagName,
                        type: el.getAttribute('type'),
                        ariaLabel: el.getAttribute('aria-label'),
                        text: el.textContent.trim(),
                    }));
                    const achips = Array.from(document.querySelectorAll('#sheet .achip')).map((el) => ({
                        tag: el.tagName,
                        type: el.getAttribute('type'),
                        ariaLabel: el.getAttribute('aria-label'),
                        text: el.textContent.trim(),
                    }));
                    return { bars, swatches, achips };
                }"""
            )
            self.assertGreaterEqual(len(sheet_audit["bars"]), 3)
            for b in sheet_audit["bars"]:
                self.assertEqual(b["tabindex"], "0", f"Missing tabindex on #{b['id']}")
                self.assertEqual(b["role"], "slider", f"Missing role=slider on #{b['id']}")
                self.assertTrue(b["ariaLabel"], f"Missing aria-label on #{b['id']}")
                self.assertIsNotNone(b["min"])
                self.assertIsNotNone(b["max"])
                self.assertIsNotNone(b["now"])

            self.assertGreater(len(sheet_audit["swatches"]), 0)
            for sw in sheet_audit["swatches"]:
                self.assertEqual(sw["tag"], "BUTTON")
                self.assertEqual(sw["type"], "button")
                self.assertTrue(sw["ariaLabel"] or sw["text"])

            self.assertGreater(len(sheet_audit["achips"]), 0)
            for ac in sheet_audit["achips"]:
                self.assertEqual(ac["tag"], "BUTTON")
                self.assertEqual(ac["type"], "button")
                self.assertTrue(ac["ariaLabel"] or ac["text"])

            # Keyboard arrow keys on #barB should update aria-valuenow and send light turn_on call
            bar_b = page.locator("#barB")
            bar_b.focus()
            initial_now = int(bar_b.get_attribute("aria-valuenow"))
            _RecordingHAHandler.calls = []
            page.keyboard.press("ArrowRight")
            after_right = int(bar_b.get_attribute("aria-valuenow"))
            self.assertGreater(after_right, initial_now)
            page.wait_for_timeout(100)
            self.assertTrue(
                any(path == "/api/services/light/turn_on" and data.get("entity_id") == "light.living_room_lr1" for path, data in _RecordingHAHandler.calls),
                f"Expected light/turn_on call on ArrowRight, got {_RecordingHAHandler.calls}",
            )

            page.keyboard.press("ArrowLeft")
            after_left = int(bar_b.get_attribute("aria-valuenow"))
            self.assertEqual(after_left, initial_now)

            page.keyboard.press("ArrowUp")
            self.assertGreater(int(bar_b.get_attribute("aria-valuenow")), initial_now)
            page.keyboard.press("ArrowDown")
            self.assertEqual(int(bar_b.get_attribute("aria-valuenow")), initial_now)

            # Pointer drag on #barB still works and updates aria-valuenow
            box = bar_b.bounding_box()
            self.assertIsNotNone(box)
            page.mouse.move(box["x"] + box["width"] * 0.8, box["y"] + box["height"] * 0.5)
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] * 0.85, box["y"] + box["height"] * 0.5)
            page.mouse.up()
            after_drag = int(bar_b.get_attribute("aria-valuenow"))
            self.assertGreaterEqual(after_drag, 75)
            self.assertLessEqual(after_drag, 95)

            # Swatch keyboard activation updates hue slider aria-valuenow and aria-pressed
            red_swatch = page.locator("#sheet button.swatch", has_text="Red")
            red_swatch.focus()
            page.keyboard.press("Enter")
            self.assertEqual(red_swatch.get_attribute("aria-pressed"), "true")
            self.assertEqual(page.locator("#barH").get_attribute("aria-valuenow"), "0")

            # Animation chip keyboard activation toggles aria-pressed and shows Stop button
            first_anim = page.locator("#sheet button.achip:not(.stop)").first
            first_anim.focus()
            page.keyboard.press("Space")
            self.assertEqual(first_anim.get_attribute("aria-pressed"), "true")
            stop_btn = page.locator("#sheet button.achip.stop")
            self.assertFalse("hide" in (stop_btn.get_attribute("class") or ""))
            stop_btn.focus()
            page.keyboard.press("Enter")
            self.assertEqual(first_anim.get_attribute("aria-pressed"), "false")

            # Room sheet #barR slider keyboard check
            page.evaluate("() => window.amap.core.openRoomSheet('living_room')")
            page.wait_for_selector("#sheet.show #barR")
            bar_r = page.locator("#barR")
            self.assertEqual(bar_r.get_attribute("role"), "slider")
            self.assertEqual(bar_r.get_attribute("tabindex"), "0")
            bar_r.focus()
            r_before = int(bar_r.get_attribute("aria-valuenow"))
            page.keyboard.press("ArrowRight")
            self.assertGreater(int(bar_r.get_attribute("aria-valuenow")), r_before)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_auth_overlay_dialog_label_and_alert_semantics(self):
        context, page, console_errors, page_errors = self._open_map_page(authenticated=False)
        try:
            auth_audit = page.evaluate(
                """() => {
                    const ov = document.getElementById('deckAuthOverlay');
                    const titleId = ov.getAttribute('aria-labelledby');
                    const titleEl = titleId ? document.getElementById(titleId) : null;
                    const inp = document.getElementById('deckAuthInput');
                    const lbl = document.querySelector('label[for="deckAuthInput"]');
                    const err = document.getElementById('deckAuthErr');
                    return {
                        role: ov.getAttribute('role'),
                        modal: ov.getAttribute('aria-modal'),
                        titleId,
                        titleText: titleEl ? titleEl.textContent.trim() : '',
                        hasLabel: Boolean(lbl),
                        labelText: lbl ? lbl.textContent.trim() : '',
                        labelsCount: inp && inp.labels ? inp.labels.length : 0,
                        errRole: err.getAttribute('role'),
                        errLive: err.getAttribute('aria-live'),
                    };
                }"""
            )
            self.assertEqual(auth_audit["role"], "dialog")
            self.assertEqual(auth_audit["modal"], "true")
            self.assertEqual(auth_audit["titleId"], "deckAuthTitle")
            self.assertIn("MAP AUTH REQUIRED", auth_audit["titleText"])
            self.assertTrue(auth_audit["hasLabel"])
            self.assertIn("bearer token", auth_audit["labelText"].lower())
            self.assertGreaterEqual(auth_audit["labelsCount"], 1)
            self.assertEqual(auth_audit["errRole"], "alert")
            self.assertEqual(auth_audit["errLive"], "assertive")

            # Submitting empty token populates alert region
            page.click("#deckAuthBtn")
            self.assertIn("Enter a valid deck token", page.locator("#deckAuthErr").text_content())
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
