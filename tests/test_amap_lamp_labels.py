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


class MockHAStateServer:
    """In-process mock Home Assistant REST API for lamp label tests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.reset_states()

    def reset_states(self, unreachable_ids=None):
        unreachable_ids = set(unreachable_ids or ())
        with self.lock:
            self.states = {}
            for eid, name in KNOWN_LIGHTS:
                if eid in unreachable_ids:
                    self.states[eid] = {
                        "entity_id": eid,
                        "state": "unavailable",
                        "attributes": {"friendly_name": name},
                    }
                else:
                    self.states[eid] = {
                        "entity_id": eid,
                        "state": "on",
                        "attributes": {
                            "friendly_name": name,
                            "brightness": 180,
                            "supported_color_modes": ["brightness"],
                        },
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

        return Handler


class TestAmapLampLabels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_labels_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_LABELS\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-labels"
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

    def _open_map(self, width, height, kiosk=False, init_script=None):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        if init_script:
            page.add_init_script(init_script)
        kiosk_q = "&kiosk=1" if kiosk else ""
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset{kiosk_q}",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_function(
            "() => window.amap.bridge && window.amap.bridge.connected && Object.keys(window.amap.core.states).length >= 17"
        )
        return context, page

    def _label_style(self, page, entity_id="light.living_room_lr1", expected_opacity=None):
        if expected_opacity is not None:
            page.wait_for_function(
                """([eid, target]) => {
                    const entry = window.amap && window.amap.core && window.amap.core._lampEls && window.amap.core._lampEls[eid];
                    if (!entry) return false;
                    return Math.abs(parseFloat(getComputedStyle(entry.lbl).opacity) - target) < 0.001;
                }""",
                arg=[entity_id, expected_opacity],
                timeout=2000,
            )
        return page.evaluate(
            """(eid) => {
                const entry = window.amap.core._lampEls[eid];
                const cs = getComputedStyle(entry.lbl);
                const btn = document.getElementById('bLabels');
                const wrap = document.querySelector('.amap');
                return {
                    opacity: parseFloat(cs.opacity),
                    fontSize: parseFloat(cs.fontSize),
                    btnOn: btn.classList.contains('on'),
                    ariaPressed: btn.getAttribute('aria-pressed'),
                    btnHidden: getComputedStyle(btn).display === 'none',
                    wrapClasses: Array.from(wrap.classList),
                };
            }""",
            entity_id,
        )

    def test_viewport_default_label_visibility_and_font_size(self):
        self.mock_ha_store.reset_states(unreachable_ids=["light.hallway_hall"])

        # 960x600 (TB-X704V tablet): labels visible by default at 0.85, 12.5px
        ctx, page = self._open_map(960, 600)
        try:
            st = self._label_style(page, "light.living_room_lr1", expected_opacity=0.85)
            self.assertAlmostEqual(st["opacity"], 0.85, places=2)
            self.assertAlmostEqual(st["fontSize"], 12.5, places=1)
            self.assertTrue(st["btnOn"])
            self.assertEqual(st["ariaPressed"], "true")

            ur = self._label_style(page, "light.hallway_hall", expected_opacity=1.0)
            self.assertAlmostEqual(ur["opacity"], 1.0, places=2)
        finally:
            ctx.close()

        # 360x640 (mobile): labels visible by default at 0.85, 12.5px
        ctx, page = self._open_map(360, 640)
        try:
            st = self._label_style(page, "light.living_room_lr1", expected_opacity=0.85)
            self.assertAlmostEqual(st["opacity"], 0.85, places=2)
            self.assertAlmostEqual(st["fontSize"], 12.5, places=1)
            self.assertTrue(st["btnOn"])
            self.assertEqual(st["ariaPressed"], "true")
        finally:
            ctx.close()

        # 1440x900 (desktop fine pointer): reachable labels hidden at 0, unreachable at 1
        ctx, page = self._open_map(1440, 900)
        try:
            st = self._label_style(page, "light.living_room_lr1", expected_opacity=0.0)
            self.assertAlmostEqual(st["opacity"], 0.0, places=2)
            self.assertAlmostEqual(st["fontSize"], 11.0, places=1)
            self.assertFalse(st["btnOn"])
            self.assertEqual(st["ariaPressed"], "false")

            ur = self._label_style(page, "light.hallway_hall", expected_opacity=1.0)
            self.assertAlmostEqual(ur["opacity"], 1.0, places=2)
        finally:
            ctx.close()

    def test_toggle_persistence_and_priority_rules(self):
        self.mock_ha_store.reset_states(unreachable_ids=["light.hallway_hall"])

        # Desktop 1440x900: toggle ON -> persists across reload -> toggle OFF -> persists
        ctx, page = self._open_map(1440, 900)
        try:
            page.locator("#bLabels").click()
            st = self._label_style(page, "light.living_room_lr1", expected_opacity=0.85)
            self.assertAlmostEqual(st["opacity"], 0.85, places=2)
            self.assertTrue(st["btnOn"])
            self.assertEqual(st["ariaPressed"], "true")
            self.assertEqual(page.evaluate("() => localStorage.getItem('amap_labels')"), "on")

            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                "() => window.amap && window.amap.bridge && window.amap.bridge.connected && Object.keys(window.amap.core.states).length >= 17"
            )
            st_reload = self._label_style(page, "light.living_room_lr1", expected_opacity=0.85)
            self.assertAlmostEqual(st_reload["opacity"], 0.85, places=2)
            self.assertTrue(st_reload["btnOn"])
            self.assertEqual(st_reload["ariaPressed"], "true")

            page.locator("#bLabels").click()
            st_off = self._label_style(page, "light.living_room_lr1", expected_opacity=0.0)
            self.assertAlmostEqual(st_off["opacity"], 0.0, places=2)
            self.assertFalse(st_off["btnOn"])
            self.assertEqual(st_off["ariaPressed"], "false")
            self.assertEqual(page.evaluate("() => localStorage.getItem('amap_labels')"), "off")

            # Unreachable (.off-marks), selection (.sel), and edit mode (.edit) still reveal labels at 1
            ur = self._label_style(page, "light.hallway_hall", expected_opacity=1.0)
            self.assertAlmostEqual(ur["opacity"], 1.0, places=2)

            page.evaluate("() => window.amap.core._lampEls['light.living_room_lr1'].g.classList.add('sel')")
            self.assertAlmostEqual(
                self._label_style(page, "light.living_room_lr1", expected_opacity=1.0)["opacity"],
                1.0,
                places=2,
            )
            page.evaluate("() => window.amap.core._lampEls['light.living_room_lr1'].g.classList.remove('sel')")

            page.evaluate("() => window.amap.core.setEdit(true)")
            self.assertAlmostEqual(
                self._label_style(page, "light.living_room_lr1", expected_opacity=1.0)["opacity"],
                1.0,
                places=2,
            )
            page.evaluate("() => window.amap.core.setEdit(false)")
        finally:
            ctx.close()

        # Narrow 960x600: single click turns default-on labels OFF and persists across reload
        ctx, page = self._open_map(960, 600)
        try:
            self.assertAlmostEqual(self._label_style(page, expected_opacity=0.85)["opacity"], 0.85, places=2)
            page.locator("#bLabels").click()
            st = self._label_style(page, expected_opacity=0.0)
            self.assertAlmostEqual(st["opacity"], 0.0, places=2)
            self.assertFalse(st["btnOn"])
            self.assertEqual(st["ariaPressed"], "false")
            self.assertEqual(page.evaluate("() => localStorage.getItem('amap_labels')"), "off")

            page.reload(wait_until="domcontentloaded")
            page.wait_for_function(
                "() => window.amap && window.amap.bridge && window.amap.bridge.connected && Object.keys(window.amap.core.states).length >= 17"
            )
            st_reload = self._label_style(page, expected_opacity=0.0)
            self.assertAlmostEqual(st_reload["opacity"], 0.0, places=2)
            self.assertFalse(st_reload["btnOn"])
        finally:
            ctx.close()

    def test_kiosk_mode_visibility_and_idle_dimming(self):
        self.mock_ha_store.reset_states()

        # Kiosk mode at 960x600 keeps #bLabels visible while hiding #bEdit and #bAllOff
        ctx, page = self._open_map(960, 600, kiosk=True)
        try:
            vis = page.evaluate(
                """() => ({
                    labels: getComputedStyle(document.getElementById('bLabels')).display !== 'none',
                    edit: getComputedStyle(document.getElementById('bEdit')).display !== 'none',
                    allOff: getComputedStyle(document.getElementById('bAllOff')).display !== 'none',
                })"""
            )
            self.assertTrue(vis["labels"])
            self.assertFalse(vis["edit"])
            self.assertFalse(vis["allOff"])

            # Idle mode dims persistent narrow-viewport labels to 0.25
            page.evaluate("() => document.querySelector('.amap').classList.add('idle')")
            self.assertAlmostEqual(self._label_style(page, expected_opacity=0.25)["opacity"], 0.25, places=2)

            # Toggling labels off while idle keeps them at 0
            page.evaluate("() => window.amap.core.setLabels('off')")
            self.assertAlmostEqual(self._label_style(page, expected_opacity=0.0)["opacity"], 0.0, places=2)

            # Toggling labels on while idle dims them to 0.25
            page.evaluate("() => window.amap.core.setLabels('on')")
            self.assertAlmostEqual(self._label_style(page, expected_opacity=0.25)["opacity"], 0.25, places=2)
        finally:
            ctx.close()

        # Desktop 1440x900 default idle must NOT reveal hidden labels
        ctx, page = self._open_map(1440, 900)
        try:
            page.evaluate("() => document.querySelector('.amap').classList.add('idle')")
            page.wait_for_timeout(250)
            self.assertAlmostEqual(self._label_style(page)["opacity"], 0.0, places=2)
        finally:
            ctx.close()

    def test_kitchen_adjacent_labels_do_not_overlap(self):
        self.mock_ha_store.reset_states()
        ctx, page = self._open_map(960, 600)
        try:
            boxes = page.evaluate(
                """() => ['light.kitchen_ki1', 'light.kitchen_ki2', 'light.kitchen_ki3', 'light.kitchen_ki4'].map((id) => {
                    const b = window.amap.core._lampEls[id].lbl.getBBox();
                    return { id, x: b.x, y: b.y, w: b.width, h: b.height };
                })"""
            )
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    a, b = boxes[i], boxes[j]
                    overlap_x = a["x"] < b["x"] + b["w"] and b["x"] < a["x"] + a["w"]
                    overlap_y = a["y"] < b["y"] + b["h"] and b["y"] < a["y"] + a["h"]
                    self.assertFalse(
                        overlap_x and overlap_y,
                        f"Kitchen lamp labels overlap: {a} vs {b}",
                    )
        finally:
            ctx.close()

    def test_restricted_localstorage_falls_back_cleanly(self):
        self.mock_ha_store.reset_states()
        restrict_script = """
        (() => {
            const origGet = Storage.prototype.getItem;
            const origSet = Storage.prototype.setItem;
            Storage.prototype.getItem = function(k) {
                if (k === 'amap_labels') throw new DOMException('Blocked', 'SecurityError');
                return origGet.apply(this, arguments);
            };
            Storage.prototype.setItem = function(k, v) {
                if (k === 'amap_labels') throw new DOMException('Blocked', 'SecurityError');
                return origSet.apply(this, arguments);
            };
        })();
        """
        ctx, page = self._open_map(960, 600, init_script=restrict_script)
        try:
            st = self._label_style(page, expected_opacity=0.85)
            self.assertAlmostEqual(st["opacity"], 0.85, places=2)
            self.assertTrue(st["btnOn"])
            page.locator("#bLabels").click()
            st_off = self._label_style(page, expected_opacity=0.0)
            self.assertAlmostEqual(st_off["opacity"], 0.0, places=2)
            self.assertFalse(st_off["btnOn"])
        finally:
            ctx.close()

    def test_chrome56_syntax_compatibility(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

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
        self.assertIsNone(re.search(r"\bcatch\s*\{", scanned), "Optional catch binding is not supported in Chrome 56")


if __name__ == "__main__":
    unittest.main()
