#!/usr/bin/env python3
"""Playwright browser regression tests for Ghost Deck UI interactions and reconnect behavior."""

import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML_PATH = os.path.join(REPO_ROOT, "deck", "index.html")


def _sample_stage2():
    now = time.time()
    return {
        "state": {
            "lte": "LIVE",
            "wifi": "LIVE",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "wifi_networks": 2,
            "lte_diag_bytes": 4096,
            "lte_cells": [
                {"pci": 101, "earfcn": 1500, "rsrp": -72, "t": now, "src": "diag"},
            ],
        },
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "ALPHA_NET",
                "chan": 6,
                "mhz": 2437,
                "rssi": -54,
                "cipher": "WPA2",
                "first": now - 600,
                "last": now,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "BRAVO_5G",
                "chan": 36,
                "mhz": 5180,
                "rssi": -66,
                "cipher": "WPA3",
                "first": now - 300,
                "last": now,
            },
        ],
        "ring": [],
        "phy": {"last_rssi": -72, "vals": [-75, -73, -72]},
        "ha_ts": now - 15,
    }


def _sample_hists():
    now = time.time()
    # 16 samples across distinct 5-min buckets so loadGraph() selects nodes and edges
    pts_a = [[now - (i * 300), -54 - (i % 5)] for i in range(16)]
    pts_b = [[now - (i * 300), -66 - (i % 4)] for i in range(16)]
    pts_c = [[now - (i * 300), -72 - (i % 3)] for i in range(16)]
    return {
        "w:aa:bb:cc:dd:ee:01": pts_a,
        "w:aa:bb:cc:dd:ee:02": pts_b,
        "c:101": pts_c,
    }


class _MockDeckState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.stage2_fail = False
            self.stage2_calls = 0
            self.actions = []
            self.contact_requests = []


def _make_handler(state: _MockDeckState, index_bytes: bytes):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(index_bytes)))
                self.end_headers()
                self.wfile.write(index_bytes)
                return

            if path == "/api/stage2":
                with state.lock:
                    state.stage2_calls += 1
                    fail = state.stage2_fail
                if fail:
                    self._send_json({"err": "upstream down"}, code=503)
                else:
                    self._send_json(_sample_stage2())
                return

            if path == "/api/wifi":
                self._send_json(_sample_stage2()["wifi"])
                return

            if path == "/api/hists":
                self._send_json(_sample_hists())
                return

            if path == "/api/hist":
                self._send_json({"phy": [[time.time() - 60, -72], [time.time(), -70]], "cellcounts": []})
                return

            if path == "/api/meta":
                self._send_json({"watch": [], "occ": {"2.4G": 1, "SUB5": 1, "5G": 1}, "presence_1h": 3})
                return

            if path == "/api/insights":
                self._send_json(
                    {
                        "contacts": {
                            "w:aa:bb:cc:dd:ee:01": {"label": "ALPHA_NET", "last_ago": 5, "close": -54, "close_ago": 10, "dwell_h": 1.2, "slope": 0.5},
                            "w:aa:bb:cc:dd:ee:02": {"label": "BRAVO_5G", "last_ago": 8, "close": -66, "close_ago": 12, "dwell_h": 0.9, "slope": -0.2},
                            "c:101": {"label": "PCI 101", "last_ago": 3, "close": -72, "close_ago": 5, "dwell_h": 2.0, "slope": 0.0},
                        },
                        "arrivals": [],
                        "approaching": [],
                        "receding": [],
                    }
                )
                return

            if path == "/api/contact":
                key = (qs.get("key") or [""])[0]
                with state.lock:
                    state.contact_requests.append(key)
                now = time.time()
                self._send_json(
                    {
                        "key": key,
                        "facts": {
                            "ssid": "ALPHA_NET" if key.endswith("01") else "BRAVO_5G",
                            "bssid": key[2:] if key.startswith("w:") else None,
                            "mhz": 2437 if key.endswith("01") else 5180,
                            "chan": 6,
                            "rssi": -54,
                            "first": now - 600,
                            "last": now,
                        },
                        "active_days_7d": 3,
                        "note": "",
                        "watch": False,
                        "hist": [
                            [now - 300, -82],
                            [now - 240, -70],
                            [now - 180, -64],
                            [now - 120, -58],
                            [now - 60, -52],
                            [now, -48],
                        ],
                    }
                )
                return

            if path == "/api/estate":
                self._send_json({"battery_pct": 88, "usb_online": "1", "daemons_up": 5, "daemons_total": 5, "rfdb_bytes": 1048576, "alerts_n": 0, "uptime_s": 3600, "ts": time.time()})
                return

            if path == "/api/actlog":
                self._send_json([])
                return

            if path == "/api/field_prov":
                self._send_json({"fix_n": 0, "streak": 0, "nofix_n": 0, "last_fix_ts": 0, "ring_n": 0, "talk_n": 0, "alerts_n": 0})
                return

            if path == "/api/field":
                self._send_json({"keys": [], "evts": [], "watch": [], "mins": 1440, "t1": time.time()})
                return

            if path == "/api/exports":
                self._send_json({"exports": []})
                return

            if path == "/api/operator/list":
                self._send_json({"items": [], "active": None, "grok_ready": False})
                return

            if path.startswith("/api/"):
                self._send_json({})
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = {}

            if parsed.path == "/api/action":
                with state.lock:
                    state.actions.append(payload)
                self._send_json({"ok": True, "msg": "executed " + str(payload.get("action", ""))})
                return

            self._send_json({"ok": True})

    return Handler


WS_STUB_SCRIPT = """
(() => {
  window.__wsInstances = [];
  window.__wsMode = "open_once";
  class MockWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0; // CONNECTING
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
      window.__wsInstances.push(this);
      const mode = window.__wsMode;
      if (mode === "close_immediately") {
        setTimeout(() => {
          this.readyState = 3;
          if (this.onclose) this.onclose({ code: 1006 });
        }, 10);
      } else if (mode === "open_once") {
        setTimeout(() => {
          this.readyState = 1;
          if (this.onopen) this.onopen({});
        }, 10);
      }
    }
    close() {
      this.readyState = 3;
      if (this.onclose) this.onclose({ code: 1000 });
    }
    send() {}
    __emitMessage(obj) {
      this.readyState = 1;
      if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) });
    }
    __emitClose() {
      this.readyState = 3;
      if (this.onclose) this.onclose({ code: 1006 });
    }
  }
  MockWebSocket.CONNECTING = 0;
  MockWebSocket.OPEN = 1;
  MockWebSocket.CLOSING = 2;
  MockWebSocket.CLOSED = 3;
  window.WebSocket = MockWebSocket;
})();
"""


@unittest.skipIf(sync_playwright is None, "playwright is not installed in this Python environment")
class TestDeckUIInteractions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML_PATH, "rb") as fh:
            cls.index_bytes = fh.read()
        cls.state = _MockDeckState()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(cls.state, cls.index_bytes))
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.state.reset()
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900}, has_touch=True)
        self.page = self.context.new_page()
        self.page_errors = []
        self.page.on("pageerror", lambda err: self.page_errors.append(str(err)))
        self.page.add_init_script(WS_STUB_SCRIPT)

    def tearDown(self):
        self.context.close()

    def _open_deck(self, send_ws_frame=True):
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        # Remove boot splash immediately for deterministic interaction testing
        self.page.evaluate(
            """() => {
                const bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                setView('hud');
            }"""
        )
        if send_ws_frame:
            payload = _sample_stage2()
            self.page.wait_for_function("() => window.__wsInstances.length > 0")
            self.page.evaluate("(d) => window.__wsInstances[0].__emitMessage(d)", payload)
            self.page.wait_for_function("() => window.HUD_PEAKS && window.HUD_PEAKS.length > 0")

    def test_hud_scope_touch_tap_and_mouse_hover(self):
        self._open_deck()
        # Ensure no prior mousemove hover state
        self.page.evaluate("() => { HUD_HOVER = null; }")
        peak_info = self.page.evaluate(
            """() => {
                const sc = document.getElementById('hudScopeC');
                const r = sc.getBoundingClientRect();
                const p = HUD_PEAKS[0];
                return {
                    skey: p.c.skey,
                    clientX: r.left + (p.x / 1818) * r.width,
                    clientY: r.top + r.height * 0.5
                };
            }"""
        )
        # Dispatch direct click without prior mousemove (simulating touch tap)
        self.page.evaluate(
            """({clientX, clientY}) => {
                const sc = document.getElementById('hudScopeC');
                sc.dispatchEvent(new MouseEvent('click', {bubbles: true, clientX, clientY}));
            }""",
            peak_info,
        )
        self.page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
        self.assertEqual(self.page.evaluate("() => DRAWK"), peak_info["skey"])

        # Close drawer and verify mouse hover highlighting still works
        self.page.evaluate("() => { closeDrawer(); HUD_HOVER = null; }")
        self.page.evaluate(
            """({clientX, clientY}) => {
                const sc = document.getElementById('hudScopeC');
                sc.dispatchEvent(new MouseEvent('mousemove', {bubbles: true, clientX, clientY}));
            }""",
            peak_info,
        )
        self.assertEqual(self.page.evaluate("() => HUD_HOVER"), peak_info["skey"])
        hi_key = self.page.evaluate(
            """() => {
                const el = document.querySelector('#cb .row.hi');
                return el ? el.getAttribute('data-k') : null;
            }"""
        )
        self.assertEqual(hi_key, peak_info["skey"])

        # Empty HUD_PEAKS edge case does not throw or open drawer
        self.page.evaluate(
            """({clientX, clientY}) => {
                HUD_PEAKS = [];
                HUD_HOVER = null;
                const sc = document.getElementById('hudScopeC');
                sc.dispatchEvent(new MouseEvent('click', {bubbles: true, clientX, clientY}));
            }""",
            peak_info,
        )
        self.assertEqual(self.page.evaluate("() => document.getElementById('drawer').style.display"), "none")
        self.assertEqual(self.page_errors, [])

    def test_graph_canvas_click_opens_drawer_and_handles_empty(self):
        self._open_deck()
        self.page.wait_for_function("() => Object.keys(HISTS || {}).length >= 2")
        self.page.evaluate("() => setView('graph')")
        self.page.wait_for_function("() => GN && GN.nodes && GN.nodes.length > 0")

        node_info = self.page.evaluate(
            """() => {
                const gc = document.getElementById('graphC');
                const r = gc.getBoundingClientRect();
                const n = GN.nodes[0];
                return {
                    k: n.k,
                    clientX: r.left + (n.x / 1864) * r.width,
                    clientY: r.top + (n.y / 940) * r.height
                };
            }"""
        )
        self.page.evaluate(
            """({clientX, clientY}) => {
                const gc = document.getElementById('graphC');
                gc.dispatchEvent(new MouseEvent('click', {bubbles: true, clientX, clientY}));
            }""",
            node_info,
        )
        self.page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")
        self.assertEqual(self.page.evaluate("() => DRAWK"), node_info["k"])

        # Empty GN.nodes edge case
        self.page.evaluate(
            """({clientX, clientY}) => {
                closeDrawer();
                GN = {nodes: [], edges: []};
                const gc = document.getElementById('graphC');
                gc.dispatchEvent(new MouseEvent('click', {bubbles: true, clientX, clientY}));
            }""",
            node_info,
        )
        self.assertEqual(self.page.evaluate("() => document.getElementById('drawer').style.display"), "none")
        self.assertEqual(self.page_errors, [])

    def test_swipe_navigation_all_views_and_blocked_targets(self):
        self._open_deck()

        def dispatch_swipe(selector, x0, y0, x1, y1):
            self.page.evaluate(
                """({selector, x0, y0, x1, y1}) => {
                    const target = document.querySelector(selector);
                    const start = new Event('touchstart', {bubbles: true, cancelable: true});
                    Object.defineProperty(start, 'touches', {value: [{clientX: x0, clientY: y0}]});
                    target.dispatchEvent(start);
                    const end = new Event('touchend', {bubbles: true, cancelable: true});
                    Object.defineProperty(end, 'changedTouches', {value: [{clientX: x1, clientY: y1}]});
                    target.dispatchEvent(end);
                }""",
                {"selector": selector, "x0": x0, "y0": y0, "x1": x1, "y1": y1},
            )

        expected_order = ["wifi", "lte", "alr", "fx", "field", "pres", "graph", "act", "hud"]
        for expected in expected_order:
            dispatch_swipe("#main", 500, 300, 300, 300)
            self.assertEqual(self.page.evaluate("() => VIEW"), expected)

        # Unknown VIEW value falls back cleanly to index 0
        self.page.evaluate("() => { VIEW = 'bogus'; }")
        dispatch_swipe("#main", 500, 300, 300, 300)
        self.assertEqual(self.page.evaluate("() => VIEW"), "wifi")

        # Swipe starting on #tmsl is ignored
        self.page.evaluate("() => { setView('hud'); document.getElementById('tmrail').style.display = 'flex'; }")
        dispatch_swipe("#tmsl", 500, 50, 300, 50)
        self.assertEqual(self.page.evaluate("() => VIEW"), "hud")

        # Swipe starting inside an open .ovl overlay is ignored
        self.page.evaluate("() => { document.getElementById('drawer').style.display = 'block'; }")
        dispatch_swipe("#drawer", 600, 200, 350, 200)
        self.assertEqual(self.page.evaluate("() => VIEW"), "hud")

        # Swipe starting on a form select is ignored
        self.page.evaluate("() => { document.getElementById('drawer').style.display = 'none'; setView('graph'); }")
        dispatch_swipe("#sigSel", 400, 500, 200, 500)
        self.assertEqual(self.page.evaluate("() => VIEW"), "graph")
        self.assertEqual(self.page_errors, [])

    def test_keyboard_shortcuts_and_focus_guards(self):
        self._open_deck()
        # Keys 6..9 match 06 FIELD, 07 PRES, 08 GRAPH, 09 ACT
        for key, expected_view in [("6", "field"), ("7", "pres"), ("8", "graph"), ("9", "act"), ("1", "hud")]:
            self.page.keyboard.press(key)
            self.assertEqual(self.page.evaluate("() => VIEW"), expected_view)

        # Function entries '[', ']', 'l' invoke time machine functions instead of setView()
        self.page.keyboard.press("[")
        self.assertEqual(self.page.evaluate("() => VIEW"), "hud")
        self.assertTrue(self.page.evaluate("() => TM.on"))
        self.assertIn("REPLAY -5m", self.page.locator("#tmv").inner_text())

        self.page.keyboard.press("[")
        self.assertIn("REPLAY -10m", self.page.locator("#tmv").inner_text())

        self.page.keyboard.press("]")
        self.assertIn("REPLAY -5m", self.page.locator("#tmv").inner_text())

        self.page.keyboard.press("l")
        self.assertFalse(self.page.evaluate("() => TM.on"))
        self.assertEqual(self.page.locator("#tmv").inner_text(), "LIVE")

        # Focus guards for INPUT, TEXTAREA, SELECT, and contentEditable
        self.page.evaluate("() => { document.getElementById('opDrawer').style.display = 'block'; document.getElementById('opPrompt').focus(); }")
        self.page.keyboard.press("6")
        self.page.keyboard.press("/")
        self.page.keyboard.press("[")
        self.assertEqual(self.page.evaluate("() => VIEW"), "hud")
        self.assertNotEqual(self.page.evaluate("() => document.getElementById('pal').style.display"), "block")
        self.assertFalse(self.page.evaluate("() => TM.on"))

        # Escape still closes open .ovl overlays even while focused in TEXTAREA
        self.page.evaluate("() => { document.getElementById('rep').style.display = 'block'; }")
        self.page.keyboard.press("Escape")
        open_ovls = self.page.evaluate(
            "() => Array.from(document.querySelectorAll('.ovl')).filter(e => e.style.display === 'block').length"
        )
        self.assertEqual(open_ovls, 0)

        # SELECT focus guard
        self.page.evaluate("() => { setView('graph'); document.getElementById('sigSel').focus(); }")
        self.page.keyboard.press("1")
        self.assertEqual(self.page.evaluate("() => VIEW"), "graph")

        # contentEditable focus guard
        self.page.evaluate(
            """() => {
                const d = document.createElement('div');
                d.id = 'testEditable';
                d.contentEditable = 'true';
                d.tabIndex = 0;
                document.body.appendChild(d);
                d.focus();
            }"""
        )
        self.page.keyboard.press("1")
        self.assertEqual(self.page.evaluate("() => VIEW"), "graph")
        self.assertEqual(self.page_errors, [])

    def test_scene_row_gap_click_and_valid_scene(self):
        self._open_deck()
        self.page.evaluate("() => setView('act')")

        # Click non-button label and gap space inside #sceneRow
        self.page.evaluate(
            """() => {
                const sr = document.getElementById('sceneRow');
                sr.querySelector('.dim').click();
                sr.click();
                applyScene(null);
                applyScene('');
            }"""
        )
        self.assertEqual(self.page_errors, [])
        self.assertEqual(self.page.evaluate("() => VIEW"), "act")

        # Clicking a real scene button still works
        self.page.locator('#sceneRow [data-s="hunt"]').click()
        self.assertEqual(self.page.evaluate("() => VIEW"), "graph")
        self.assertIn("HUNT", self.page.locator("#sceneLbl").inner_text())
        self.assertEqual(self.page_errors, [])

    def test_destructive_acts_two_tap_confirmation_and_disarm(self):
        self._open_deck()
        self.page.evaluate("() => setView('act')")

        # Non-destructive action executes on single click
        self.page.locator('#actGrid [data-a="decode"]').click()
        self.page.wait_for_timeout(150)
        self.assertEqual([a.get("action") for a in self.state.actions], ["decode"])

        # Destructive actions require two taps
        for action_name in ("baseline", "reload_kiosk", "selfpull"):
            self.state.actions.clear()
            btn = self.page.locator(f'#actGrid [data-a="{action_name}"]')
            orig_text = btn.inner_text()

            # First tap arms confirmation without firing
            btn.click()
            self.page.wait_for_timeout(100)
            self.assertEqual(self.state.actions, [])
            self.assertIn("CONFIRM", btn.inner_text())
            self.assertTrue(btn.evaluate("el => el.classList.contains('confirming')"))

            # Second tap fires exactly once and disarms
            btn.click()
            self.page.wait_for_timeout(150)
            self.assertEqual([a.get("action") for a in self.state.actions], [action_name])
            self.assertEqual(btn.inner_text(), orig_text)
            self.assertFalse(btn.evaluate("el => el.classList.contains('confirming')"))

            # Immediate 3rd tap re-arms instead of firing a duplicate
            btn.click()
            self.page.wait_for_timeout(100)
            self.assertEqual(len(self.state.actions), 1)
            self.assertTrue(btn.evaluate("el => el.classList.contains('confirming')"))
            # Disarm via timeout check on last iteration, or clean up
            self.page.evaluate("(a) => disarmAct(a)", action_name)

        # Verify disarm timeout automatically resets an armed destructive action
        self.state.actions.clear()
        self.page.clock.install()
        btn = self.page.locator('#actGrid [data-a="baseline"]')
        btn.click()
        self.assertTrue(btn.evaluate("el => el.classList.contains('confirming')"))
        self.page.clock.run_for(4100)
        self.assertFalse(btn.evaluate("el => el.classList.contains('confirming')"))
        self.assertEqual(btn.inner_text(), "BASELINE")
        self.assertEqual(self.state.actions, [])
        self.assertEqual(self.page_errors, [])

    def test_draw_dw_plots_history_line_pixels(self):
        self._open_deck()
        self.page.evaluate("() => openDrawer('w:aa:bb:cc:dd:ee:01')")
        self.page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'")

        orange_pixels = self.page.evaluate(
            """() => {
                const c = document.getElementById('dwC');
                const data = c.getContext('2d').getImageData(20, 10, 820, 140).data;
                let count = 0;
                for (let i = 0; i < data.length; i += 4) {
                    const r = data[i], g = data[i+1], b = data[i+2], a = data[i+3];
                    if (a > 128 && r > 200 && g > 40 && g < 130 && b < 40) count++;
                }
                return count;
            }"""
        )
        self.assertGreater(orange_pixels, 100, "Expected drawDW() to stroke orange (#FF4F00) history line pixels")
        self.assertEqual(self.page_errors, [])

    def test_ws_reconnect_poll_fallback_and_link_down_transitions(self):
        # Use fake clock paused at a fixed time to deterministically step through reconnect and poll timers
        self.page.clock.install(time=1700000000000)
        self.page.clock.pause_at(1700000000000)
        self.page.add_init_script(
            """(() => {
                window.__wsMode = "close_immediately";
                localStorage.setItem("deck_swr_v1", JSON.stringify({
                    ts: 1700000000000 - 5000,
                    M: { state: { lte: "LIVE", wifi: "LIVE" }, watchdog: { alerts: [] }, wifi: [] },
                    OCC: {},
                    PRES: 0,
                    WATCH: {},
                    INS: null
                }));
            })();"""
        )
        self.state.stage2_fail = True
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        self.page.evaluate("() => { const bz = document.getElementById('bootz'); if (bz) bz.remove(); }")

        # Initial cached render
        self.assertTrue(self.page.evaluate("() => IS_CACHED"))
        self.assertIn("CACHED", self.page.locator("#sub").inner_text())

        # First WS closes -> schedules 2000ms retry -> second WS closes -> starts poll() + 10000ms WS retry
        self.page.clock.run_for(20)
        self.assertEqual(self.page.evaluate("() => window.__wsInstances.length"), 1)
        self.page.clock.run_for(2050)
        self.assertEqual(self.page.evaluate("() => window.__wsInstances.length"), 2)

        # Wait for the failed /api/stage2 fetch to settle
        self.page.wait_for_function("() => document.getElementById('sub').textContent.indexOf('LINK DOWN') >= 0")
        self.assertFalse(self.page.evaluate("() => IS_CACHED"))
        self.assertEqual(self.page.evaluate("() => document.getElementById('light').className"), "alert")
        self.assertEqual(self.page.evaluate("() => window.pollOn"), 1)

        # Restore /api/stage2 -> next poll clears IS_CACHED, updates cache, and leaves LINK DOWN
        self.state.stage2_fail = False
        self.page.evaluate("() => { _lastSave = 0; localStorage.removeItem('deck_swr_v1'); }")
        self.page.clock.run_for(3050)
        self.page.wait_for_function("() => document.getElementById('sub').textContent.indexOf('LINK DOWN') < 0")
        self.assertFalse(self.page.evaluate("() => IS_CACHED"))
        self.assertIsNotNone(self.page.evaluate("() => localStorage.getItem('deck_swr_v1')"))

        # Now allow WS reconnect to succeed when the periodic 10000ms retry fires
        ws_before = self.page.evaluate("() => window.__wsInstances.length")
        self.page.evaluate('() => { window.__wsMode = "open_once"; }')
        self.page.clock.run_for(7100)
        ws_after = self.page.evaluate("() => window.__wsInstances.length")
        self.assertEqual(ws_after, ws_before + 1, "Expected periodic WebSocket reconnect retry")

        # Deliver live WS message -> stops HTTP polling timer
        self.page.evaluate("(d) => window.__wsInstances[window.__wsInstances.length - 1].__emitMessage(d)", _sample_stage2())
        self.assertEqual(self.page.evaluate("() => window.pollOn"), 0)
        self.assertIsNone(self.page.evaluate("() => _pollTimer"))

        # Advancing clock further does not issue extra /api/stage2 polls or overlapping WS sockets
        stage2_count_after_ws = self.state.stage2_calls
        self.page.clock.run_for(6500)
        self.assertEqual(self.state.stage2_calls, stage2_count_after_ws)
        self.assertEqual(self.page.evaluate("() => window.__wsInstances.length"), ws_after)
        self.assertEqual(self.page_errors, [])


if __name__ == "__main__":
    unittest.main()
