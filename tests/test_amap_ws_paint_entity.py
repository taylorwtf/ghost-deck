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
AMAP_JS = os.path.join(DECK_DIR, "amap_es56.js")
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


class MockHAWsServer:
    """In-process mock Home Assistant REST API with CORS support for direct WS+REST testing."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset_states()

    def reset_states(self):
        with self.lock:
            self.states = {}
            self.service_calls = []
            for eid, name in KNOWN_LIGHTS:
                is_on = eid == "light.living_room_lr1"
                attrs = {"friendly_name": name, "supported_color_modes": ["brightness"]}
                if is_on:
                    attrs["brightness"] = 204  # 80%
                self.states[eid] = {
                    "entity_id": eid,
                    "state": "on" if is_on else "off",
                    "attributes": attrs,
                }
            self.states["sun.sun"] = {
                "entity_id": "sun.sun",
                "state": "above_horizon",
                "attributes": {"friendly_name": "Sun"},
            }
            self.states["weather.home"] = {
                "entity_id": "weather.home",
                "state": "partlycloudy",
                "attributes": {
                    "friendly_name": "Home Weather",
                    "temperature": 72,
                    "temperature_unit": "°F",
                    "humidity": 45,
                },
            }

    def set_entity(self, state_obj):
        with self.lock:
            self.states[state_obj["entity_id"]] = state_obj

    def make_handler(self):
        store = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send_cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, If-None-Match")

            def _send_json(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self._send_cors()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self):
                self.send_response(204)
                self._send_cors()
                self.end_headers()

            def do_GET(self):
                if self.path == "/api/states" or self.path.startswith("/api/states?"):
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
                    with store.lock:
                        store.service_calls.append({"service": "turn_on", "data": data})
                        eid = data.get("entity_id")
                        if eid in store.states:
                            st = store.states[eid]
                            st["state"] = "on"
                            if "brightness" in data:
                                st["attributes"]["brightness"] = data["brightness"]
                    self._send_json(200, [])
                    return
                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        store.service_calls.append({"service": "turn_off", "data": data})
                        eid = data.get("entity_id")
                        if eid in store.states:
                            st = store.states[eid]
                            st["state"] = "off"
                            st["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return
                self._send_json(404, {"message": "Unknown service"})

        return Handler


WS_STUB_SCRIPT = r"""
(function () {
  var sockets = [];
  function FakeWebSocket(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    sockets.push(this);
    var self = this;
    setTimeout(function () {
      self.readyState = 1;
      if (self.onopen) self.onopen({});
      if (self.onmessage) {
        self.onmessage({ data: JSON.stringify({ type: "auth_ok" }) });
      }
    }, 0);
  }
  FakeWebSocket.CONNECTING = 0;
  FakeWebSocket.OPEN = 1;
  FakeWebSocket.CLOSING = 2;
  FakeWebSocket.CLOSED = 3;
  FakeWebSocket.prototype.send = function (msg) {
    this.sent.push(JSON.parse(msg));
  };
  FakeWebSocket.prototype.close = function () {
    this.readyState = 3;
    if (this.onclose) this.onclose({});
  };
  FakeWebSocket.prototype._emit = function (obj) {
    if (this.onmessage) {
      this.onmessage({ data: JSON.stringify(obj) });
    }
  };
  window.__fakeWS = sockets;
  window.WebSocket = FakeWebSocket;
})();
"""


class TestAmapWsPaintEntity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_paint_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_WS_PAINT\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-ws-paint"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha_store = MockHAWsServer()
        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), cls.mock_ha_store.make_handler())
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        cls.mock_ha_url = f"http://127.0.0.1:{cls.mock_ha.server_port}"
        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = cls.mock_ha_url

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

    def _open_map_with_ws(self):
        self.mock_ha_store.reset_states()
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = ctx.new_page()
        page.add_init_script(WS_STUB_SCRIPT)
        page.goto(f"{self.base_url}/map?deck_token={self.deck_token}", wait_until="networkidle")
        page.wait_for_function(
            "() => window.amap && window.amap.core && window.amap.core.statesLoaded === true",
            timeout=10000,
        )
        # Switch RestBridge to direct mock HA origin + token so wsConnect() opens the stubbed WebSocket.
        page.evaluate(
            """(haUrl) => {
                var b = window.amap.bridge;
                b.clearPollTimer();
                b.base = haUrl;
                b.token = "TEST_HA_TOKEN_WS_PAINT";
                b.wsConnect();
            }""",
            self.mock_ha_url,
        )
        page.wait_for_function(
            "() => window.__fakeWS && window.__fakeWS.length > 0 && window.__fakeWS[0].sent.length >= 2",
            timeout=5000,
        )
        return ctx, page

    def _emit_ws_state(self, page, state_obj):
        self.mock_ha_store.set_entity(state_obj)
        page.evaluate(
            """(st) => {
                var ws = window.__fakeWS[window.__fakeWS.length - 1];
                ws._emit({ type: "event", event: { new_state: st } });
            }""",
            state_obj,
        )

    def _snapshot(self, page):
        return page.evaluate(
            """() => {
                var core = window.amap.core;
                var tray = core.el("#tray");
                var chips = core.el("#chips");
                var headers = Array.prototype.slice.call(tray.querySelectorAll("h2")).map(function (el) {
                    return el.textContent.trim();
                });
                var items = {};
                Array.prototype.slice.call(tray.querySelectorAll(".item")).forEach(function (el) {
                    var eid = el.getAttribute("data-light") || "";
                    var n = el.querySelector(".nm");
                    var v = el.querySelector(".sub");
                    items[eid] = {
                        name: n ? n.textContent.trim() : "",
                        val: v ? v.textContent.trim() : ""
                    };
                });
                var lamps = {};
                Object.keys(core._lampEls || {}).forEach(function (eid) {
                    var entry = core._lampEls[eid];
                    lamps[eid] = {
                        cls: entry.g.getAttribute("class") || "",
                        lbl: entry.lbl ? entry.lbl.textContent.trim() : ""
                    };
                });
                return {
                    chipsText: chips ? chips.textContent.trim() : "",
                    headers: headers,
                    items: items,
                    lamps: lamps,
                    lightIds: core.L.lights.map(function (l) { return l.e; })
                };
            }"""
        )

    def _install_paint_counters(self, page):
        page.evaluate(
            """() => {
                var core = window.amap.core;
                window.__paintCounts = { paintEntity: 0, paintTray: 0, paintChips: 0, mergeEntities: 0 };
                ["paintEntity", "paintTray", "paintChips", "mergeEntities"].forEach(function (fn) {
                    var orig = core[fn];
                    core[fn] = function () {
                        window.__paintCounts[fn] += 1;
                        return orig.apply(this, arguments);
                    };
                });
            }"""
        )

    def _reset_paint_counters(self, page):
        page.evaluate(
            """() => {
                window.__paintCounts = { paintEntity: 0, paintTray: 0, paintChips: 0, mergeEntities: 0 };
            }"""
        )

    def _get_paint_counters(self, page):
        return page.evaluate("() => window.__paintCounts")

    def test_ws_turn_off_unavailable_discovery_pruning_non_light_and_local_svc(self):
        ctx, page = self._open_map_with_ws()
        try:
            # Verify initial baseline state
            snap0 = self._snapshot(page)
            self.assertIn("1/17 lights", snap0["chipsText"])
            self.assertNotIn("no link", snap0["chipsText"])
            self.assertEqual(snap0["items"]["light.living_room_lr1"]["val"], "80%")
            self.assertTrue(any("Living Room" in h and "1/4" in h for h in snap0["headers"]), snap0["headers"])

            self._install_paint_counters(page)

            # 1) External WebSocket turn-off for light.living_room_lr1
            self._reset_paint_counters(page)
            self._emit_ws_state(
                page,
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "off",
                    "attributes": {"friendly_name": "Living 1", "supported_color_modes": ["brightness"]},
                },
            )
            snap1 = self._snapshot(page)
            self.assertNotIn("on", snap1["lamps"]["light.living_room_lr1"]["cls"].split())
            self.assertEqual(snap1["lamps"]["light.living_room_lr1"]["lbl"], "Living 1")
            self.assertEqual(snap1["items"]["light.living_room_lr1"]["val"], "off")
            self.assertTrue(any("Living Room" in h and "0/4" in h for h in snap1["headers"]), snap1["headers"])
            self.assertIn("0/17 lights", snap1["chipsText"])

            # Subsequent setStates poll must be a no-op and preserve consistency
            self._reset_paint_counters(page)
            page.evaluate("() => window.amap.bridge.poll()")
            counts_after_poll1 = self._get_paint_counters(page)
            self.assertEqual(counts_after_poll1["paintTray"], 0)
            self.assertEqual(counts_after_poll1["paintChips"], 0)
            snap1_poll = self._snapshot(page)
            self.assertEqual(snap1_poll["items"]["light.living_room_lr1"]["val"], "off")
            self.assertIn("0/17 lights", snap1_poll["chipsText"])

            # 2) External WebSocket unavailable transition for light.kitchen_ki1
            self._emit_ws_state(
                page,
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "unavailable",
                    "attributes": {"friendly_name": "Kitchen 1", "supported_color_modes": ["brightness"]},
                },
            )
            snap2 = self._snapshot(page)
            self.assertEqual(snap2["items"]["light.kitchen_ki1"]["val"], "no link")
            self.assertIn("1 no link", snap2["chipsText"])
            self.assertIn("no link", snap2["lamps"]["light.kitchen_ki1"]["lbl"])

            self._reset_paint_counters(page)
            page.evaluate("() => window.amap.bridge.poll()")
            counts_after_poll2 = self._get_paint_counters(page)
            self.assertEqual(counts_after_poll2["paintTray"], 0)
            self.assertEqual(counts_after_poll2["paintChips"], 0)
            snap2_poll = self._snapshot(page)
            self.assertEqual(snap2_poll["items"]["light.kitchen_ki1"]["val"], "no link")
            self.assertIn("1 no link", snap2_poll["chipsText"])

            # 3) External WebSocket new-light discovery for light.patio_string
            self._reset_paint_counters(page)
            self._emit_ws_state(
                page,
                {
                    "entity_id": "light.patio_string",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Patio String",
                        "brightness": 179,
                        "supported_color_modes": ["brightness"],
                        "suggested_area": "living_room",
                    },
                },
            )
            counts_disc = self._get_paint_counters(page)
            self.assertEqual(counts_disc["mergeEntities"], 1)
            snap3 = self._snapshot(page)
            self.assertIn("light.patio_string", snap3["lightIds"])
            self.assertIn("light.patio_string", snap3["lamps"])
            self.assertIn("light.patio_string", snap3["items"])
            self.assertEqual(snap3["items"]["light.patio_string"]["name"], "Patio String")
            self.assertEqual(snap3["items"]["light.patio_string"]["val"], "70%")
            self.assertIn("1/18 lights", snap3["chipsText"])
            self.assertIn("1 no link", snap3["chipsText"])

            self._reset_paint_counters(page)
            page.evaluate("() => window.amap.bridge.poll()")
            counts_after_poll3 = self._get_paint_counters(page)
            self.assertEqual(counts_after_poll3["paintTray"], 0)
            self.assertEqual(counts_after_poll3["paintChips"], 0)
            snap3_poll = self._snapshot(page)
            self.assertIn("light.patio_string", snap3_poll["lightIds"])
            self.assertIn("light.patio_string", snap3_poll["lamps"])
            self.assertIn("light.patio_string", snap3_poll["items"])
            self.assertIn("1/18 lights", snap3_poll["chipsText"])
            self.assertIn("1 no link", snap3_poll["chipsText"])

            # Optional screenshot capture for visual verification
            screenshot_path = os.environ.get("AMAP_WS_SCREENSHOT_PATH")
            if screenshot_path:
                page.screenshot(path=screenshot_path)

            # 4) WebSocket attributes.available === false preserves placed lamp and marks it unreachable (no link)
            self._reset_paint_counters(page)
            self._emit_ws_state(
                page,
                {
                    "entity_id": "light.patio_string",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Patio String",
                        "available": False,
                        "supported_color_modes": ["brightness"],
                    },
                },
            )
            counts_unavail = self._get_paint_counters(page)
            self.assertEqual(counts_unavail["mergeEntities"], 0)
            snap4 = self._snapshot(page)
            self.assertIn("light.patio_string", snap4["lightIds"])
            self.assertIn("light.patio_string", snap4["lamps"])
            self.assertIn("light.patio_string", snap4["items"])
            self.assertEqual(snap4["items"]["light.patio_string"]["val"], "no link")
            self.assertIn("no link", snap4["lamps"]["light.patio_string"]["lbl"])
            self.assertIn("0/18 lights", snap4["chipsText"])
            self.assertIn("2 no link", snap4["chipsText"])

            self._reset_paint_counters(page)
            page.evaluate("() => window.amap.bridge.poll()")
            counts_after_poll4 = self._get_paint_counters(page)
            self.assertEqual(counts_after_poll4["paintTray"], 0)
            self.assertEqual(counts_after_poll4["paintChips"], 0)
            snap4_poll = self._snapshot(page)
            self.assertIn("light.patio_string", snap4_poll["lightIds"])
            self.assertEqual(snap4_poll["items"]["light.patio_string"]["val"], "no link")
            self.assertIn("0/18 lights", snap4_poll["chipsText"])
            self.assertIn("2 no link", snap4_poll["chipsText"])

            # 4b) Hidden entity in L.hidden receiving WebSocket event does not trigger mergeEntities or resurrect
            page.evaluate(
                """() => {
                    var core = window.amap.core;
                    core.L.hidden = ["switch.hidden_plug"];
                }"""
            )
            self._reset_paint_counters(page)
            self._emit_ws_state(
                page,
                {
                    "entity_id": "switch.hidden_plug",
                    "state": "on",
                    "attributes": {"friendly_name": "Hidden Plug"},
                },
            )
            counts_hidden = self._get_paint_counters(page)
            self.assertEqual(counts_hidden["mergeEntities"], 0)
            snap4b = self._snapshot(page)
            self.assertNotIn("switch.hidden_plug", snap4b["lightIds"])

            # 5) Non-light WebSocket update syncs _prevSigs so next poll does not repeat paintChips
            self._reset_paint_counters(page)
            self._emit_ws_state(
                page,
                {
                    "entity_id": "weather.home",
                    "state": "sunny",
                    "attributes": {
                        "friendly_name": "Home Weather",
                        "temperature": 78,
                        "temperature_unit": "°F",
                        "humidity": 40,
                    },
                },
            )
            snap5 = self._snapshot(page)
            self.assertIn("sunny 78°F", snap5["chipsText"])

            self._reset_paint_counters(page)
            page.evaluate("() => window.amap.bridge.poll()")
            counts_after_poll5 = self._get_paint_counters(page)
            self.assertEqual(counts_after_poll5["paintChips"], 0)

            # 6) Local MapCore._svc call paints tray and chips once per paintEntity call
            self._reset_paint_counters(page)
            ok = page.evaluate("() => window.amap.core.turnOn('light.living_room_lr1', 50)")
            self.assertTrue(ok)
            counts_svc = self._get_paint_counters(page)
            self.assertEqual(counts_svc["paintEntity"], 1)
            self.assertEqual(counts_svc["paintTray"], 1)
            self.assertEqual(counts_svc["paintChips"], 1)
            snap6 = self._snapshot(page)
            self.assertEqual(snap6["items"]["light.living_room_lr1"]["val"], "50%")
            self.assertIn("1/18 lights", snap6["chipsText"])
        finally:
            ctx.close()

    def test_chrome56_es5_syntax_in_modified_methods(self):
        node = shutil.which("node")
        if node:
            proc = subprocess.run([node, "--check", AMAP_JS], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(AMAP_JS, "r", encoding="utf-8") as f:
            src = f.read()

        pe_start = src.index("paintEntity(e) {")
        pe_end = src.index("paintTray() {", pe_start)
        pe_block = src[pe_start:pe_end]
        for forbidden in (r"\blet\b", r"\bconst\b", r"=>", r"`"):
            self.assertIsNone(
                re.search(forbidden, pe_block),
                f"Found non-ES5 token {forbidden} in paintEntity",
            )


if __name__ == "__main__":
    unittest.main()
