"""Static Chrome 56 guards and Playwright accessibility audit for AMap ARIA labels, roles, and tabindex."""

import os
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
from tests.test_amap_keyboard_focus_manager import _MockHAServer


class TestAmapAriaStaticGuards(unittest.TestCase):
    def test_chrome56_syntax_and_aria_markup(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        html_path = os.path.join(DECK_DIR, "map_es56.html")

        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as fh:
            js = fh.read()
        with open(html_path, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Icon buttons have aria-label
        self.assertIn('id="bUndo" class="icon hide" title="Undo (Cmd/Ctrl+Z)" aria-label="Undo"', js)
        self.assertIn('id="bGear" class="icon hide" title="Connection" aria-label="Connection"', js)
        self.assertIn('id="bHome" class="icon" title="Reset view" aria-label="Reset view"', js)

        # Toast live region & sheet dialog semantics
        self.assertIn('<div id="toast" role="status" aria-live="polite" aria-atomic="true"></div>', js)
        self.assertIn('<div id="sheet" role="dialog" aria-modal="true" aria-hidden="true" tabindex="-1"></div>', js)

        # Label[for] bindings in #dlgSettings and #dlgImport
        for target_id in ("tok", "origin", "voiceUrl", "bmode", "fileIn", "jsonIn"):
            self.assertIn(f'<label for="{target_id}">', js, f"Missing <label for=\"{target_id}\">")

        # Auth overlay dialog, label[for], and alert semantics in map_es56.html
        self.assertIn('ov.setAttribute("role", "dialog");', html)
        self.assertIn('ov.setAttribute("aria-modal", "true");', html)
        self.assertIn('ov.setAttribute("aria-labelledby", "deckAuthTitle");', html)
        self.assertIn('<label for="deckAuthInput"', html)
        self.assertIn('id="deckAuthErr" role="alert" aria-live="assertive"', html)
        self.assertNotIn(":focus-visible", html)
        self.assertNotIn(":focus-visible", js)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapAriaAccessibilityAuditBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_aria_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write("TEST_HA_TOKEN_ARIA\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-aria-audit"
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

    def test_tray_header_toast_and_svg_aria_audit(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            audit = page.evaluate(
                """() => {
                    const iconBtns = ['#bUndo', '#bGear', '#bHome'].map(sel => {
                        const el = document.querySelector(sel);
                        return {
                            sel,
                            ariaLabel: el ? el.getAttribute('aria-label') : null,
                            title: el ? el.getAttribute('title') : null,
                        };
                    });
                    const toast = document.getElementById('toast');
                    const trayItems = Array.from(document.querySelectorAll('#tray .item[data-light]'));
                    const svgLamps = Array.from(document.querySelectorAll('#svg g.lamp[data-light]'));
                    const svgRooms = Array.from(document.querySelectorAll('#svg polygon.room[data-room]'));
                    return {
                        iconBtns,
                        toast: {
                            role: toast.getAttribute('role'),
                            live: toast.getAttribute('aria-live'),
                            atomic: toast.getAttribute('aria-atomic'),
                        },
                        trayCount: trayItems.length,
                        trayRolesOk: trayItems.every(el => el.getAttribute('role') === 'button' && el.getAttribute('tabindex') === '0'),
                        trayNamesOk: trayItems.every(el => (el.textContent || '').trim().length > 0),
                        lampCount: svgLamps.length,
                        lampRolesOk: svgLamps.every(el => el.getAttribute('role') === 'button' && el.getAttribute('tabindex') === '0' && (el.getAttribute('aria-label') || '').trim().length > 0),
                        roomCount: svgRooms.length,
                        roomRolesOk: svgRooms.every(el => el.getAttribute('role') === 'button' && el.getAttribute('tabindex') === '0' && (el.getAttribute('aria-label') || '').trim().length > 0),
                    };
                }"""
            )
            self.assertEqual([b["ariaLabel"] for b in audit["iconBtns"]], ["Undo", "Connection", "Reset view"])
            self.assertEqual(audit["toast"], {"role": "status", "live": "polite", "atomic": "true"})
            self.assertEqual(audit["trayCount"], 17)
            self.assertTrue(audit["trayRolesOk"])
            self.assertTrue(audit["trayNamesOk"])
            self.assertEqual(audit["lampCount"], 17)
            self.assertTrue(audit["lampRolesOk"])
            self.assertEqual(audit["roomCount"], 8)
            self.assertTrue(audit["roomRolesOk"])

            # Verify edit-mode tray controls also have accessible names
            page.locator("#bEdit").click()
            page.wait_for_selector("#tray button[data-del]")
            edit_audit = page.evaluate(
                """() => {
                    const inps = Array.from(document.querySelectorAll('#tray .item input'));
                    const dels = Array.from(document.querySelectorAll('#tray button[data-del]'));
                    const rms = Array.from(document.querySelectorAll('#tray button[data-rm]'));
                    return {
                        inpCount: inps.length,
                        inpsLabeled: inps.every(el => (el.getAttribute('aria-label') || '').trim().length > 0),
                        delCount: dels.length,
                        delsLabeled: dels.every(el => (el.getAttribute('aria-label') || '').trim().length > 0),
                        rmCount: rms.length,
                        rmsLabeled: rms.every(el => (el.getAttribute('aria-label') || '').trim().length > 0),
                    };
                }"""
            )
            self.assertGreater(edit_audit["inpCount"], 0)
            self.assertTrue(edit_audit["inpsLabeled"])
            self.assertGreater(edit_audit["delCount"], 0)
            self.assertTrue(edit_audit["delsLabeled"])
            self.assertGreater(edit_audit["rmCount"], 0)
            self.assertTrue(edit_audit["rmsLabeled"])

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_sheet_sliders_swatches_chips_roles_values_and_pointer_drag(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # Open color-capable light sheet via Space on tray item (verifying scroll suppression too)
            page.evaluate(
                "() => { document.getElementById('tray').scrollTop = 0; document.querySelector('#tray .item[data-light=\"light.living_room_lr1\"]').focus(); }"
            )
            page.keyboard.press("Space")
            page.wait_for_selector("#sheet.show #barS")
            self.assertEqual(page.evaluate("() => document.getElementById('tray').scrollTop"), 0)

            light_sheet_audit = page.evaluate(
                """() => {
                    const s = document.getElementById('sheet');
                    const bars = ['#barB', '#barK', '#barH', '#barS'].map(sel => {
                        const el = s.querySelector(sel);
                        return {
                            sel,
                            role: el && el.getAttribute('role'),
                            tabindex: el && el.getAttribute('tabindex'),
                            label: el && el.getAttribute('aria-label'),
                            min: el && el.getAttribute('aria-valuemin'),
                            max: el && el.getAttribute('aria-valuemax'),
                            now: el && el.getAttribute('aria-valuenow'),
                        };
                    });
                    const swatches = Array.from(s.querySelectorAll('.swatch'));
                    const chips = Array.from(s.querySelectorAll('.achip'));
                    return {
                        sheetRole: s.getAttribute('role'),
                        sheetModal: s.getAttribute('aria-modal'),
                        sheetLabelledBy: s.getAttribute('aria-labelledby'),
                        bars,
                        swatchCount: swatches.length,
                        swatchesOk: swatches.every(el => el.getAttribute('role') === 'button' && el.getAttribute('tabindex') === '0' && (el.textContent || '').trim().length > 0),
                        chipCount: chips.length,
                        chipsOk: chips.every(el => el.getAttribute('role') === 'button' && el.getAttribute('tabindex') === '0' && (el.textContent || '').trim().length > 0),
                    };
                }"""
            )
            self.assertEqual(light_sheet_audit["sheetRole"], "dialog")
            self.assertEqual(light_sheet_audit["sheetModal"], "true")
            self.assertEqual(light_sheet_audit["sheetLabelledBy"], "sheetTitle")
            for bar in light_sheet_audit["bars"]:
                self.assertEqual(bar["role"], "slider", f"Unexpected role on {bar}")
                self.assertEqual(bar["tabindex"], "0", f"Unexpected tabindex on {bar}")
                self.assertTrue(bar["label"], f"Missing aria-label on {bar}")
                self.assertIsNotNone(bar["min"], f"Missing aria-valuemin on {bar}")
                self.assertIsNotNone(bar["max"], f"Missing aria-valuemax on {bar}")
                self.assertIsNotNone(bar["now"], f"Missing aria-valuenow on {bar}")
            self.assertEqual(light_sheet_audit["swatchCount"], 14)
            self.assertTrue(light_sheet_audit["swatchesOk"])
            self.assertGreater(light_sheet_audit["chipCount"], 1)
            self.assertTrue(light_sheet_audit["chipsOk"])

            # Keyboard ArrowRight updates aria-valuenow on #barB
            page.evaluate("() => document.getElementById('barB').focus()")
            before_now = int(page.evaluate("() => document.getElementById('barB').getAttribute('aria-valuenow')"))
            page.keyboard.press("ArrowRight")
            after_now = int(page.evaluate("() => document.getElementById('barB').getAttribute('aria-valuenow')"))
            self.assertEqual(after_now, min(100, before_now + 5))

            # Pointer drag on #barB still works and updates aria-valuenow
            page.wait_for_function(
                """() => {
                    const s = document.querySelector("#sheet");
                    if (!s || !s.classList.contains("show")) return false;
                    const tf = getComputedStyle(s).transform;
                    return tf === "none" || tf === "matrix(1, 0, 0, 1, 0, 0)";
                }"""
            )
            self.mock_ha_store.clear_calls()
            bar_b = page.locator("#barB")
            bar_b.wait_for(state="visible")
            bar_b.hover()
            box = bar_b.bounding_box()
            self.assertIsNotNone(box)
            page.mouse.move(box["x"] + box["width"] * 0.25, box["y"] + box["height"] * 0.5)
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] * 0.80, box["y"] + box["height"] * 0.5, steps=5)
            page.mouse.up()
            page.wait_for_timeout(120)
            drag_now = int(page.evaluate("() => document.getElementById('barB').getAttribute('aria-valuenow')"))
            self.assertGreaterEqual(drag_now, 70)
            self.assertLessEqual(drag_now, 90)
            self.assertTrue(any(c["path"].endswith("/turn_on") for c in self.mock_ha_store.get_calls()))

            # Room sheet slider #barR has slider role and aria attributes
            page.keyboard.press("Escape")
            page.evaluate("() => document.querySelector('#svg polygon.room[data-room=\"kitchen\"]').focus()")
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show #barR")
            bar_r = page.evaluate(
                """() => {
                    const el = document.getElementById('barR');
                    return {
                        role: el.getAttribute('role'),
                        tabindex: el.getAttribute('tabindex'),
                        label: el.getAttribute('aria-label'),
                        min: el.getAttribute('aria-valuemin'),
                        max: el.getAttribute('aria-valuemax'),
                        now: el.getAttribute('aria-valuenow'),
                    };
                }"""
            )
            self.assertEqual(bar_r["role"], "slider")
            self.assertEqual(bar_r["tabindex"], "0")
            self.assertEqual(bar_r["label"], "All lamps to level")
            self.assertEqual(bar_r["min"], "0")
            self.assertEqual(bar_r["max"], "100")
            self.assertIsNotNone(bar_r["now"])

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()

    def test_dialogs_label_associations_and_auth_overlay_semantics(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # #dlgSettings & #dlgImport label[for] associations and aria-labelledby
            dlg_audit = page.evaluate(
                """() => {
                    const settings = document.getElementById('dlgSettings');
                    const imp = document.getElementById('dlgImport');
                    const controls = ['tok', 'origin', 'voiceUrl', 'bmode', 'fileIn', 'jsonIn'].map(id => {
                        const el = document.getElementById(id);
                        const lbl = document.querySelector('label[for="' + id + '"]');
                        return {
                            id,
                            exists: !!el,
                            hasLabelFor: !!lbl,
                            labelText: lbl ? lbl.textContent.trim() : '',
                            labelsPropCount: el && el.labels ? el.labels.length : 0,
                        };
                    });
                    return {
                        settingsLabelledBy: settings.getAttribute('aria-labelledby'),
                        settingsTitleExists: !!document.getElementById('dlgSettingsTitle'),
                        impLabelledBy: imp.getAttribute('aria-labelledby'),
                        impTitleExists: !!document.getElementById('dlgImportTitle'),
                        controls,
                    };
                }"""
            )
            self.assertEqual(dlg_audit["settingsLabelledBy"], "dlgSettingsTitle")
            self.assertTrue(dlg_audit["settingsTitleExists"])
            self.assertEqual(dlg_audit["impLabelledBy"], "dlgImportTitle")
            self.assertTrue(dlg_audit["impTitleExists"])
            for ctrl in dlg_audit["controls"]:
                self.assertTrue(ctrl["exists"], f"Missing control {ctrl}")
                self.assertTrue(ctrl["hasLabelFor"], f"Missing label[for] for {ctrl['id']}")
                self.assertTrue(ctrl["labelText"], f"Empty label text for {ctrl['id']}")
                self.assertGreaterEqual(ctrl["labelsPropCount"], 1, f"el.labels empty for {ctrl['id']}")

            # #deckAuthOverlay dialog, label[for], and role="alert"
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay")
            auth_audit = page.evaluate(
                """() => {
                    const ov = document.getElementById('deckAuthOverlay');
                    const title = document.getElementById('deckAuthTitle');
                    const inp = document.getElementById('deckAuthInput');
                    const lbl = document.querySelector('label[for="deckAuthInput"]');
                    const err = document.getElementById('deckAuthErr');
                    return {
                        role: ov.getAttribute('role'),
                        modal: ov.getAttribute('aria-modal'),
                        labelledby: ov.getAttribute('aria-labelledby'),
                        tabindex: ov.getAttribute('tabindex'),
                        titleText: title ? title.textContent.trim() : '',
                        hasLabelFor: !!lbl,
                        labelsPropCount: inp && inp.labels ? inp.labels.length : 0,
                        errRole: err.getAttribute('role'),
                        errLive: err.getAttribute('aria-live'),
                    };
                }"""
            )
            self.assertEqual(auth_audit["role"], "dialog")
            self.assertEqual(auth_audit["modal"], "true")
            self.assertEqual(auth_audit["labelledby"], "deckAuthTitle")
            self.assertEqual(auth_audit["tabindex"], "-1")
            self.assertIn("MAP AUTH REQUIRED", auth_audit["titleText"])
            self.assertTrue(auth_audit["hasLabelFor"])
            self.assertGreaterEqual(auth_audit["labelsPropCount"], 1)
            self.assertEqual(auth_audit["errRole"], "alert")
            self.assertEqual(auth_audit["errLive"], "assertive")

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
