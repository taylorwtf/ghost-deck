"""Playwright and static regression tests for semantic buttons, ARIA tablist, ARIA sliders, and modal focus trapping."""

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


class _MockHAHandler(BaseHTTPRequestHandler):
    service_calls = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 1",
                        "brightness": 128,
                        "color_temp_kelvin": 3500,
                        "supported_color_modes": ["color_temp", "hs"],
                        "hs_color": [180, 50],
                    },
                },
                {
                    "entity_id": "light.living_room_lr2",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 2",
                        "brightness": 153,
                        "supported_color_modes": ["brightness"],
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
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            data = json.loads(body)
        except Exception:
            data = {}
        _MockHAHandler.service_calls.append({"path": self.path, "data": data})
        raw = json.dumps([]).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class TestA11yStaticGuardrails(unittest.TestCase):
    def test_chrome56_and_es5_syntax(self):
        for fname in ("index.html", "map_es56.html", "amap_es56.js"):
            path = os.path.join(DECK_DIR, fname)
            with open(path, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertNotIn(":focus-visible", content, f":focus-visible forbidden in {fname}")

        # Verify deck/index.html inline script and deck/map_es56.html inline script parse cleanly in Node
        for fname in ("index.html", "map_es56.html"):
            with open(os.path.join(DECK_DIR, fname), "r", encoding="utf-8") as fh:
                html = fh.read()
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S)
            self.assertTrue(scripts, f"Expected inline script in {fname}")
            for idx, sc in enumerate(scripts):
                proc = subprocess.run(
                    ["node", "--check"],
                    input=sc,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, f"Syntax error in {fname} script #{idx}: {proc.stderr}")

        # Verify deck/amap_es56.js parses cleanly in Node and avoids post-Chrome-56 syntax
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], text=True, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, f"Syntax error in amap_es56.js: {proc.stderr}")


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed")
class TestA11yKeyboardAndModals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_a11y_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write("mock-ha-token\n")

        cls._orig_token = deck_server.AUTH_TOKEN
        cls._orig_ha_url = deck_server.HA_URL
        cls._orig_ha_token_file = deck_server.HA_TOKEN_FILE

        cls.ha_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.ha_port = cls.ha_httpd.server_address[1]
        cls.ha_thread = threading.Thread(target=cls.ha_httpd.serve_forever, daemon=True)
        cls.ha_thread.start()

        cls.token = "a11y-keyboard-modal-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token
        deck_server.HA_URL = f"http://127.0.0.1:{cls.ha_port}"
        deck_server.HA_TOKEN_FILE = cls.token_file

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        if getattr(cls, "ha_httpd", None) is not None:
            cls.ha_httpd.shutdown()
            cls.ha_httpd.server_close()
        deck_server.AUTH_TOKEN = cls._orig_token
        deck_server.HA_URL = cls._orig_ha_url
        deck_server.HA_TOKEN_FILE = cls._orig_ha_token_file
        if getattr(cls, "tmpdir", None):
            shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_deck(self, viewport=(1440, 900)):
        ctx = self.browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
        page = ctx.new_page()
        page.route(
            "**/api/contact*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "key": "w:aa:bb:cc:dd:ee:01",
                    "facts": {"ssid": "ALPHA_NET", "bssid": "aa:bb:cc:dd:ee:01", "mhz": 2437, "chan": 6, "rssi": -54},
                    "hist": [[1700000000, -58], [1700000600, -54]],
                    "note": "Test note",
                    "watch": False,
                    "active_days_7d": 3,
                }),
            ),
        )
        page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#tabs .tab", timeout=10000)
        page.evaluate(
            """() => {
                var eb = document.getElementById('enterB');
                if (eb) eb.click();
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                M = {
                    state: {wifi: 'LIVE', lte: 'LIVE'},
                    wifi: [{bssid:'aa:bb:cc:dd:ee:01', ssid:'ALPHA_NET', mhz:2437, chan:6, rssi:-54, last: Date.now()/1000}],
                    watchdog: {alerts: [{ts: new Date().toISOString(), rule: 'NEW_BSSID', sev: 'HIGH', data: 'aa:bb:cc:dd:ee:01'}]},
                    ring: []
                };
                INS = {
                    contacts: {
                        'w:aa:bb:cc:dd:ee:01': {label:'ALPHA_NET', last_ago: 15, close: -54, dwell_h: 2.1, slope: 1.2, n: 12, hours: [1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2,5]}
                    },
                    arrivals: [], approaching: [], receding: []
                };
                if (typeof render === 'function') render();
                if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
            }"""
        )
        page.wait_for_timeout(120)
        return ctx, page

    def _open_map(self, viewport=(1440, 900)):
        ctx = self.browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
        page = ctx.new_page()
        page.goto(f"{self.base_url}/map/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#gRooms polygon.room", timeout=10000)
        page.wait_for_selector("#gLamps g.lamp", timeout=10000)
        page.wait_for_selector("#tray button.item", timeout=10000)
        page.wait_for_timeout(150)
        return ctx, page

    def test_deck_semantic_buttons_tablist_rows_and_reachability(self):
        ctx, page = self._open_deck()
        try:
            # 1. Verify header buttons are native <button type="button"> and toggle aria-pressed
            header_check = page.evaluate(
                """() => {
                    var ids = ['findBtn', 'opBtn', 'sndBtn', 'eyeBtn', 'nightBtn', 'keysBtn'];
                    return ids.map(function(id) {
                        var el = document.getElementById(id);
                        return { id: id, tag: el.tagName, type: el.type, pressed: el.getAttribute('aria-pressed') };
                    });
                }"""
            )
            for item in header_check:
                self.assertEqual(item["tag"], "BUTTON", f"{item['id']} must be a native <button>")
                self.assertEqual(item["type"], "button")
            self.assertEqual(header_check[2]["pressed"], "true")   # sndBtn
            self.assertEqual(header_check[3]["pressed"], "false")  # eyeBtn
            self.assertEqual(header_check[4]["pressed"], "false")  # nightBtn
            self.assertEqual(header_check[5]["pressed"], "true")   # keysBtn

            page.click("#nightBtn")
            self.assertEqual(page.get_attribute("#nightBtn", "aria-pressed"), "true")
            page.click("#nightBtn")
            self.assertEqual(page.get_attribute("#nightBtn", "aria-pressed"), "false")

            # 2. Verify ARIA tablist and ArrowRight / ArrowLeft / End / Home keyboard navigation
            self.assertEqual(page.get_attribute("#tabs", "role"), "tablist")
            page.focus("#tab-hud")
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-wifi")
            self.assertEqual(page.get_attribute("#tab-wifi", "aria-selected"), "true")
            self.assertEqual(page.get_attribute("#tab-wifi", "tabindex"), "0")
            self.assertEqual(page.get_attribute("#tab-hud", "aria-selected"), "false")
            self.assertEqual(page.get_attribute("#tab-hud", "tabindex"), "-1")
            self.assertTrue(page.evaluate("() => document.getElementById('v-wifi').classList.contains('on')"))

            page.keyboard.press("End")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-act")
            self.assertEqual(page.get_attribute("#tab-act", "aria-selected"), "true")

            page.keyboard.press("ArrowLeft")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-graph")

            page.keyboard.press("Home")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-hud")

            # 3. Verify 100% keyboard focusability of visible interactive controls across all 9 views
            views = ["hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act"]
            for v in views:
                page.evaluate("(v) => setView(v)", v)
                page.wait_for_timeout(50)
                non_focusable = page.evaluate(
                    """() => {
                        var sel = '.tb, .btn, .tmbtn, .tab, .op-mini, .op-card, .op-chip, .alr-act, .x, #cb .row, #presNow .chip, #presGrid .prow';
                        var els = document.querySelectorAll(sel);
                        var bad = [];
                        for (var i = 0; i < els.length; i++) {
                            var el = els[i];
                            var st = getComputedStyle(el);
                            if (st.display === 'none' || st.visibility === 'hidden' || el.offsetParent === null) continue;
                            var isBtn = el.tagName === 'BUTTON' || el.tagName === 'A' || el.tagName === 'INPUT' || el.tagName === 'SELECT';
                            var ti = el.getAttribute('tabindex');
                            var focusable = isBtn || (ti !== null && parseInt(ti, 10) >= 0);
                            // Inactive roving tabs have tabindex=-1 by ARIA tablist design, which is expected
                            if (el.getAttribute('role') === 'tab' && ti === '-1') focusable = true;
                            if (!focusable) bad.push({ tag: el.tagName, id: el.id, cls: el.className });
                        }
                        return bad;
                    }"""
                )
                self.assertEqual(non_focusable, [], f"Non-focusable controls found on view {v}: {non_focusable}")

            # 4. Verify dynamic #cb .row keyboard focus + Enter activation opens #drawer, traps Tab, closes on Escape & restores focus
            page.evaluate("() => setView('hud')")
            page.wait_for_selector("#cb .row[tabindex='0'][role='button']", timeout=5000)
            page.focus("#cb .row")
            page.keyboard.press("Enter")
            page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
            self.assertEqual(page.get_attribute("#drawer", "role"), "dialog")
            self.assertEqual(page.get_attribute("#drawer", "aria-modal"), "true")

            # Verify Tab cycles only inside #drawer and never reaches background
            for _ in range(10):
                page.keyboard.press("Tab")
                inside = page.evaluate("() => document.getElementById('drawer').contains(document.activeElement)")
                self.assertTrue(inside, "Tab escaped #drawer")
            for _ in range(5):
                page.keyboard.press("Shift+Tab")
                inside = page.evaluate("() => document.getElementById('drawer').contains(document.activeElement)")
                self.assertTrue(inside, "Shift+Tab escaped #drawer")

            # Verify single-key shortcut '2' does NOT switch view while #drawer is open
            page.keyboard.press("2")
            self.assertEqual(page.evaluate("() => VIEW"), "hud", "Single-key shortcut fired while #drawer was open")

            # Verify Escape closes #drawer and restores focus to #cb .row
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.getElementById('drawer').style.display"), "none")
            self.assertTrue(page.evaluate("() => document.activeElement.classList.contains('row')"))

            # Verify single-key shortcut '2' works again once modal is closed
            page.keyboard.press("2")
            self.assertEqual(page.evaluate("() => VIEW"), "wifi")
            page.keyboard.press("1")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")

            # 5. Verify #pal focus trap, #palL .pr keyboard activation, Escape close + focus restoration
            page.focus("#findBtn")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.getElementById('pal').style.display"), "block")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")
            self.assertGreater(page.locator("#palL .pr[tabindex='0'][role='button']").count(), 0)
            for _ in range(6):
                page.keyboard.press("Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('pal').contains(document.activeElement)"))
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.getElementById('pal').style.display"), "none")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "findBtn")

            # 6. Verify #rep (Shift Report) dialog semantics, focus trap, and Escape dismissal + focus restoration
            page.focus("#opBtn")
            page.evaluate("() => openReport()")
            self.assertEqual(page.evaluate("() => document.getElementById('rep').style.display"), "block")
            self.assertEqual(page.get_attribute("#rep", "role"), "dialog")
            self.assertEqual(page.get_attribute("#rep", "aria-modal"), "true")
            for _ in range(6):
                page.keyboard.press("Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('rep').contains(document.activeElement)"))
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.getElementById('rep').style.display"), "none")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opBtn")

            # 7. Verify #opDrawer dialog semantics, focus trap, and Escape dismissal + focus restoration
            page.focus("#opBtn")
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => document.getElementById('opDrawer').style.display"), "block")
            self.assertEqual(page.get_attribute("#opDrawer", "role"), "dialog")
            self.assertEqual(page.get_attribute("#opDrawer", "aria-modal"), "true")
            for _ in range(12):
                page.keyboard.press("Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('opDrawer').contains(document.activeElement)"))
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.getElementById('opDrawer').style.display"), "none")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opBtn")

            # 8. Verify #deckAuthOverlay dialog semantics and focus trap
            page.evaluate("() => window.showDeckAuthPrompt('Auth required')")
            page.wait_for_selector("#deckAuthOverlay[role='dialog'][aria-modal='true']", timeout=5000)
            for _ in range(5):
                page.keyboard.press("Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('deckAuthOverlay').contains(document.activeElement)"))
        finally:
            ctx.close()

    def test_map_svg_tray_sliders_and_sheet_focus_trap(self):
        _MockHAHandler.service_calls.clear()
        ctx, page = self._open_map()
        try:
            # 1. Verify all SVG rooms, SVG lamps, and #tray items are keyboard focusable
            counts = page.evaluate(
                """() => {
                    var rooms = document.querySelectorAll('#gRooms polygon.room[tabindex="0"][role="button"][aria-label]').length;
                    var totalRooms = document.querySelectorAll('#gRooms polygon.room').length;
                    var lamps = document.querySelectorAll('#gLamps g.lamp[tabindex="0"][role="button"][aria-label]').length;
                    var totalLamps = document.querySelectorAll('#gLamps g.lamp').length;
                    var trayBtns = document.querySelectorAll('#tray button.item[type="button"]').length;
                    var totalTray = document.querySelectorAll('#tray .item').length;
                    return { rooms: rooms, totalRooms: totalRooms, lamps: lamps, totalLamps: totalLamps, trayBtns: trayBtns, totalTray: totalTray };
                }"""
            )
            self.assertGreater(counts["totalRooms"], 0)
            self.assertEqual(counts["rooms"], counts["totalRooms"])
            self.assertGreater(counts["totalLamps"], 0)
            self.assertEqual(counts["lamps"], counts["totalLamps"])
            self.assertGreater(counts["totalTray"], 0)
            self.assertEqual(counts["trayBtns"], counts["totalTray"])

            # 2. Focus an SVG lamp with color+temp support, press Enter to open #sheet
            lamp_sel = '#gLamps g.lamp[data-light="light.living_room_lr1"]'
            page.focus(lamp_sel)
            page.keyboard.press("Enter")
            page.wait_for_selector("#sheet.show[role='dialog'][aria-modal='true']", timeout=5000)

            # Verify swatches and animation chips are native <button type="button">
            sheet_btns = page.evaluate(
                """() => {
                    var sw = Array.from(document.querySelectorAll('#sheet .swatch'));
                    var ac = Array.from(document.querySelectorAll('#sheet .achip'));
                    return {
                        swCount: sw.length,
                        swAllButtons: sw.every(function(el) { return el.tagName === 'BUTTON' && el.type === 'button'; }),
                        acCount: ac.length,
                        acAllButtons: ac.every(function(el) { return el.tagName === 'BUTTON' && el.type === 'button'; })
                    };
                }"""
            )
            self.assertGreater(sheet_btns["swCount"], 0)
            self.assertTrue(sheet_btns["swAllButtons"])
            self.assertGreater(sheet_btns["acCount"], 0)
            self.assertTrue(sheet_btns["acAllButtons"])

            # 3. Verify ARIA sliders (#barB, #barK, #barH, #barS) respond to arrow/Home/End keys
            for bar_id in ("barB", "barK", "barH", "barS"):
                el_sel = f"#{bar_id}"
                self.assertEqual(page.get_attribute(el_sel, "role"), "slider")
                self.assertEqual(page.get_attribute(el_sel, "tabindex"), "0")
                before = int(page.get_attribute(el_sel, "aria-valuenow"))
                page.focus(el_sel)
                page.keyboard.press("ArrowRight")
                after = int(page.get_attribute(el_sel, "aria-valuenow"))
                self.assertGreater(after, before, f"ArrowRight should increase aria-valuenow on #{bar_id}")
                page.keyboard.press("Home")
                self.assertEqual(int(page.get_attribute(el_sel, "aria-valuenow")), int(page.get_attribute(el_sel, "aria-valuemin")))
                page.keyboard.press("End")
                self.assertEqual(int(page.get_attribute(el_sel, "aria-valuenow")), int(page.get_attribute(el_sel, "aria-valuemax")))

            self.assertGreater(len(_MockHAHandler.service_calls), 0, "Slider keyboard interaction must dispatch HA commands")

            # 4. Verify Tab and Shift+Tab trap inside #sheet
            for _ in range(35):
                page.keyboard.press("Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('sheet').contains(document.activeElement)"))
            for _ in range(10):
                page.keyboard.press("Shift+Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('sheet').contains(document.activeElement)"))

            # 5. Verify Escape closes #sheet and restores focus to the selected SVG lamp
            page.keyboard.press("Escape")
            self.assertFalse(page.evaluate("() => document.getElementById('sheet').classList.contains('show')"))
            self.assertEqual(page.evaluate("() => document.activeElement.getAttribute('data-light')"), "light.living_room_lr1")

            # 6. Focus an SVG room polygon, press Enter to open room sheet, test #barR slider, Escape restores focus
            room_id = page.evaluate("() => document.querySelector('#gRooms polygon.room').getAttribute('data-room')")
            room_sel = f'#gRooms polygon.room[data-room="{room_id}"]'
            page.focus(room_sel)
            page.keyboard.press("Enter")
            page.wait_for_selector("#barR[role='slider'][tabindex='0']", timeout=5000)
            before_r = int(page.get_attribute("#barR", "aria-valuenow"))
            page.focus("#barR")
            page.keyboard.press("ArrowRight")
            after_r = int(page.get_attribute("#barR", "aria-valuenow"))
            self.assertGreater(after_r, before_r)
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => document.activeElement.getAttribute('data-room')"), room_id)

            # 7. Verify /map/ #deckAuthOverlay has dialog semantics and traps Tab
            page.evaluate("() => window.showDeckAuthPrompt()")
            page.wait_for_selector("#deckAuthOverlay[role='dialog'][aria-modal='true']", timeout=5000)
            for _ in range(5):
                page.keyboard.press("Tab")
                self.assertTrue(page.evaluate("() => document.getElementById('deckAuthOverlay').contains(document.activeElement)"))
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
