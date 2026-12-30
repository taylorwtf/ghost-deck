"""Static Chrome 56 guards and Playwright tests for closed #sheet focus and scroll safety."""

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

KNOWN_LIGHTS = [
    ("light.living_room_lr1", "Living 1"),
    ("light.living_room_lr2", "Living 2"),
    ("light.living_room_lr3", "Living 3"),
    ("light.kitchen_ki1", "Kitchen 1"),
    ("light.kitchen_ki2", "Kitchen 2"),
    ("light.office_office_1", "Office 1"),
    ("light.bedroom_be1", "Bed 1"),
    ("light.hallway_hall", "Hall"),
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
            for eid, name in KNOWN_LIGHTS:
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "on",
                    "attributes": {
                        "friendly_name": name,
                        "brightness": 180,
                        "supported_color_modes": ["hs"],
                        "hs_color": [35, 45],
                    },
                }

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
                    if eid in store.states:
                        if self.path.endswith("/turn_off"):
                            store.states[eid]["state"] = "off"
                            store.states[eid]["attributes"].pop("brightness", None)
                        elif self.path.endswith("/turn_on"):
                            store.states[eid]["state"] = "on"
                            if "brightness" in data:
                                store.states[eid]["attributes"]["brightness"] = data["brightness"]
                self._send_json(200, [])

        return Handler


class TestAmapClosedSheetStaticGuards(unittest.TestCase):
    def test_chrome56_css_visibility_and_aria_hidden_static_guards(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            js = f.read()

        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected STYLE template literal in deck/amap_es56.js")
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))

        sheet_rule = re.search(r"\.amap #sheet\{[^}]*\}", css, re.DOTALL)
        self.assertIsNotNone(sheet_rule, "Expected .amap #sheet CSS rule")
        self.assertIn("visibility:hidden", sheet_rule.group(0))
        self.assertIn("pointer-events:none", sheet_rule.group(0))
        self.assertIn(
            "transition:transform .2s cubic-bezier(.2,.7,.2,1),visibility 0s linear .2s",
            sheet_rule.group(0),
        )

        show_rule = re.search(r"\.amap #sheet\.show\{[^}]*\}", css, re.DOTALL)
        self.assertIsNotNone(show_rule, "Expected .amap #sheet.show CSS rule")
        self.assertIn("visibility:visible", show_rule.group(0))
        self.assertIn("pointer-events:auto", show_rule.group(0))
        self.assertIn(
            "transition:transform .2s cubic-bezier(.2,.7,.2,1),visibility 0s linear 0s",
            show_rule.group(0),
        )

        self.assertIn('<div id="sheet" role="dialog" aria-modal="true" aria-hidden="true" tabindex="-1"></div>', js)
        self.assertNotIn(":focus-visible", css)
        # Ensure we do not rely on HTML inert attribute for Chrome 56 compatibility
        self.assertNotIn('setAttribute("inert"', js)
        self.assertNotIn(".inert =", js)


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestAmapClosedSheetFocusBrowser(unittest.TestCase):
    VIEWPORTS = (
        (960, 600),
        (1280, 800),
        (360, 640),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_sheet_focus_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_SHEET_FOCUS\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-closed-sheet-focus"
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

    def _open_map(self, width, height):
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

    def _assert_closed_sheet_state(self, page):
        immediate = page.evaluate(
            """() => {
                const s = document.getElementById('sheet');
                const stage = document.getElementById('stage');
                const btns = Array.from(s.querySelectorAll('button[data-act]'));
                return {
                    hasShow: s.classList.contains('show'),
                    ariaHidden: s.getAttribute('aria-hidden'),
                    btnCount: btns.length,
                    allDisabled: btns.every(b => b.disabled === true),
                    allTabNeg: btns.every(b => b.getAttribute('tabindex') === '-1'),
                    activeInSheet: s.contains(document.activeElement),
                    scrollTop: stage.scrollTop,
                    scrollLeft: stage.scrollLeft,
                };
            }"""
        )
        self.assertFalse(immediate["hasShow"])
        self.assertEqual(immediate["ariaHidden"], "true")
        self.assertGreaterEqual(immediate["btnCount"], 6)
        self.assertTrue(immediate["allDisabled"], f"Expected all [data-act] disabled: {immediate}")
        self.assertTrue(immediate["allTabNeg"], f"Expected all [data-act] tabindex=-1: {immediate}")
        self.assertFalse(immediate["activeInSheet"], f"Focus remained inside closed #sheet: {immediate}")
        self.assertEqual(immediate["scrollTop"], 0)
        self.assertEqual(immediate["scrollLeft"], 0)

        # Wait for the 200ms CSS transition to complete and verify computed visibility is hidden
        page.wait_for_function(
            "() => getComputedStyle(document.getElementById('sheet')).visibility === 'hidden'",
            timeout=1500,
        )
        after_transition = page.evaluate(
            """() => {
                const s = document.getElementById('sheet');
                const cs = getComputedStyle(s);
                return { visibility: cs.visibility, pointerEvents: cs.pointerEvents };
            }"""
        )
        self.assertEqual(after_transition["visibility"], "hidden")
        self.assertEqual(after_transition["pointerEvents"], "none")

    def test_tab_from_bhome_after_closing_sheets_across_viewports(self):
        for width, height in self.VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                self.mock_ha_store.reset()
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    # Initial state before any sheet opens
                    init_state = page.evaluate(
                        """() => {
                            const s = document.getElementById('sheet');
                            const cs = getComputedStyle(s);
                            return {
                                ariaHidden: s.getAttribute('aria-hidden'),
                                visibility: cs.visibility,
                                pointerEvents: cs.pointerEvents,
                            };
                        }"""
                    )
                    self.assertEqual(init_state["ariaHidden"], "true")
                    self.assertEqual(init_state["visibility"], "hidden")
                    self.assertEqual(init_state["pointerEvents"], "none")

                    # Open light sheet, close via Close button
                    page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
                    page.wait_for_selector("#sheet.show button[data-act='close']")
                    page.locator("#sheet button[data-act='close']").click()
                    self._assert_closed_sheet_state(page)

                    # Focus #bHome and Tab forward multiple times + press Enter
                    self.mock_ha_store.clear_calls()
                    page.evaluate("() => document.getElementById('bHome').focus()")
                    for _ in range(4):
                        page.keyboard.press("Tab")
                        tab_state = page.evaluate(
                            """() => {
                                const s = document.getElementById('sheet');
                                const stage = document.getElementById('stage');
                                return {
                                    activeInSheet: s.contains(document.activeElement),
                                    activeId: document.activeElement ? document.activeElement.id : '',
                                    scrollTop: stage.scrollTop,
                                    scrollLeft: stage.scrollLeft,
                                };
                            }"""
                        )
                        self.assertFalse(
                            tab_state["activeInSheet"],
                            f"Tab focused descendant of closed #sheet at {width}x{height}: {tab_state}",
                        )
                        self.assertEqual(tab_state["scrollTop"], 0, f"#stage.scrollTop shifted at {width}x{height}")
                        self.assertEqual(tab_state["scrollLeft"], 0, f"#stage.scrollLeft shifted at {width}x{height}")

                    # Directly test Enter immediately after one Tab from #bHome
                    page.evaluate("() => document.getElementById('bHome').focus()")
                    page.keyboard.press("Tab")
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(100)
                    light_calls = [c for c in self.mock_ha_store.get_calls() if "/api/services/light/" in c["path"]]
                    self.assertEqual(light_calls, [], f"Closed sheet dispatched HA calls: {light_calls}")

                    # Open room sheet, close via Escape while focus is inside #sheet
                    page.evaluate("() => { document.getElementById('bHome').focus(); window.amap.core.openRoomSheet('kitchen'); }")
                    page.wait_for_selector("#sheet.show button[data-act='off']")
                    page.evaluate("() => document.querySelector('#sheet button[data-act=\"off\"]').focus()")
                    page.keyboard.press("Escape")
                    self._assert_closed_sheet_state(page)
                    restored_id = page.evaluate("() => document.activeElement && document.activeElement.id")
                    self.assertEqual(restored_id, "bHome")

                    # Open light sheet without a focused opener, focus sheet button, close via Escape -> falls back to #bHome
                    page.evaluate(
                        """() => {
                            if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
                            window.amap.core.openLightSheet('light.living_room_lr1');
                        }"""
                    )
                    page.wait_for_selector("#sheet.show button[data-act='off']")
                    page.evaluate("() => document.querySelector('#sheet button[data-act=\"off\"]').focus()")
                    page.keyboard.press("Escape")
                    self._assert_closed_sheet_state(page)
                    fallback_id = page.evaluate("() => document.activeElement && document.activeElement.id")
                    self.assertEqual(fallback_id, "bHome")

                    # Open room sheet (leaves top of #svg uncovered) and close via empty canvas click
                    page.evaluate("() => window.amap.core.openRoomSheet('kitchen')")
                    page.wait_for_selector("#sheet.show button[data-act='off']")
                    page.wait_for_timeout(240)
                    click_pt = page.evaluate(
                        """() => {
                            const svgRect = document.getElementById('svg').getBoundingClientRect();
                            const sheetRect = document.getElementById('sheet').getBoundingClientRect();
                            return {
                                x: svgRect.left + 8,
                                y: svgRect.top + Math.min(8, Math.max(2, (sheetRect.top - svgRect.top) / 2)),
                                uncovered: sheetRect.top > svgRect.top + 4,
                            };
                        }"""
                    )
                    self.assertTrue(click_pt["uncovered"], f"Expected uncovered #svg above room sheet at {width}x{height}")
                    page.mouse.click(click_pt["x"], click_pt["y"])
                    self._assert_closed_sheet_state(page)

                    self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
                    self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
                finally:
                    context.close()

    def test_closed_sheet_handlers_guarded_stage_scroll_reset_and_reopen_works(self):
        self.mock_ha_store.reset()
        context, page, console_errors, page_errors = self._open_map(1280, 800)
        try:
            # Open light sheet then close it
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show button[data-act='off']")
            page.evaluate("() => window.amap.core.closeSheet()")
            self._assert_closed_sheet_state(page)

            # Manually trigger onclick on every closed sheet button (even if re-enabled artificially)
            self.mock_ha_store.clear_calls()
            page.evaluate(
                """() => {
                    const s = document.getElementById('sheet');
                    s.querySelectorAll('button[data-act]').forEach(b => {
                        if (b.dataset.act !== 'close' && typeof b.onclick === 'function') {
                            b.onclick();
                        }
                    });
                    s.querySelectorAll('.swatch, .achip').forEach(el => {
                        if (typeof el.onclick === 'function') el.onclick();
                    });
                }"""
            )
            page.wait_for_timeout(120)
            self.assertEqual(
                self.mock_ha_store.get_calls(),
                [],
                "Triggering handlers on closed sheet must dispatch zero HA requests",
            )

            # Residual #stage scroll offset guard while #sheet lacks .show
            scroll_after_guard = page.evaluate(
                """() => {
                    const stage = document.getElementById('stage');
                    stage.scrollTop = 200;
                    stage.dispatchEvent(new Event('scroll'));
                    return { scrollTop: stage.scrollTop, scrollLeft: stage.scrollLeft };
                }"""
            )
            self.assertEqual(scroll_after_guard["scrollTop"], 0)
            self.assertEqual(scroll_after_guard["scrollLeft"], 0)

            # Reopen light sheet: verify visible, aria-hidden="false", enabled, focusable, and clickable
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show button[data-act='off']")
            reopened = page.evaluate(
                """() => {
                    const s = document.getElementById('sheet');
                    const cs = getComputedStyle(s);
                    const offBtn = s.querySelector('button[data-act="off"]');
                    offBtn.focus();
                    return {
                        ariaHidden: s.getAttribute('aria-hidden'),
                        visibility: cs.visibility,
                        pointerEvents: cs.pointerEvents,
                        offDisabled: offBtn.disabled,
                        offFocused: document.activeElement === offBtn,
                    };
                }"""
            )
            self.assertEqual(reopened["ariaHidden"], "false")
            self.assertEqual(reopened["visibility"], "visible")
            self.assertEqual(reopened["pointerEvents"], "auto")
            self.assertFalse(reopened["offDisabled"])
            self.assertTrue(reopened["offFocused"])

            self.mock_ha_store.clear_calls()
            page.locator("#sheet button[data-act='off']").click()
            page.wait_for_timeout(150)
            calls = self.mock_ha_store.get_calls()
            self.assertTrue(
                any(c["path"] == "/api/services/light/turn_off" and c["data"].get("entity_id") == "light.living_room_lr1" for c in calls),
                f"Expected turn_off call after reopening light sheet, got: {calls}",
            )

            # Reopen room sheet and verify it also works cleanly
            page.evaluate("() => window.amap.core.closeSheet()")
            page.evaluate("() => window.amap.core.openRoomSheet('kitchen')")
            page.wait_for_selector("#sheet.show button[data-act='off']")
            self.mock_ha_store.clear_calls()
            page.locator("#sheet button[data-act='off']").click()
            page.wait_for_timeout(150)
            room_calls = self.mock_ha_store.get_calls()
            self.assertTrue(
                any(c["path"] == "/api/services/light/turn_off" for c in room_calls),
                f"Expected room turn_off calls after reopening room sheet, got: {room_calls}",
            )

            self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"Unexpected console errors: {console_errors}")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
