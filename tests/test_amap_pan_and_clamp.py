import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class MockHAStateServer:
    """Minimal in-process mock Home Assistant REST API for pan/clamp tests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.states = {}
        self.service_calls = []
        self.reset()

    def reset(self, brightness=153, state="on"):
        with self.lock:
            self.service_calls = []
            attrs = {
                "friendly_name": "Living 1",
                "supported_color_modes": ["brightness"],
            }
            if state == "on":
                attrs["brightness"] = brightness
            self.states = {
                "light.living_room_lr1": {
                    "entity_id": "light.living_room_lr1",
                    "state": state,
                    "attributes": attrs,
                },
                "light.kitchen_ki1": {
                    "entity_id": "light.kitchen_ki1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Kitchen 1",
                        "supported_color_modes": ["brightness"],
                        "brightness": 200,
                    },
                },
                "weather.home": {
                    "entity_id": "weather.home",
                    "state": "partlycloudy",
                    "attributes": {
                        "temperature": 68,
                        "temperature_unit": "°F",
                        "humidity": 52,
                    },
                },
            }

    def get_calls(self):
        with self.lock:
            return list(self.service_calls)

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
                if self.path == "/api/services/light/turn_on":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_on", "path": self.path, "data": data}
                        )
                        eid = data.get("entity_id")
                        if eid in store.states:
                            store.states[eid]["state"] = "on"
                            if "brightness" in data:
                                store.states[eid]["attributes"]["brightness"] = data["brightness"]
                    self._send_json(200, [])
                    return
                if self.path == "/api/services/light/turn_off":
                    with store.lock:
                        store.service_calls.append(
                            {"service": "turn_off", "path": self.path, "data": data}
                        )
                        eid = data.get("entity_id")
                        if eid in store.states:
                            store.states[eid]["state"] = "off"
                            store.states[eid]["attributes"].pop("brightness", None)
                    self._send_json(200, [])
                    return
                self._send_json(404, {"message": "Unknown service"})

        return Handler


class TestAmapPanAndClamp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_amap_pan_clamp_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN_PAN_CLAMP\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-amap-pan-clamp"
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

    def setUp(self):
        self.mock_ha_store.reset(brightness=153, state="on")

    def _open_map_page(self, width=960, height=600):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(
            """() => Boolean(
                window.amap &&
                window.amap.core &&
                window.amap.core.svg &&
                window.amap.core.ha &&
                window.amap.core.ha.connected &&
                window.amap.core.gRooms &&
                window.amap.core.gLamps &&
                window.amap.core.gLamps.querySelector('g[data-light="light.living_room_lr1"]')
            )"""
        )
        return context, page

    def _apply_200pct_text_scale_and_full_chips(self, page):
        page.evaluate(
            """() => {
                document.documentElement.style.fontSize = '200%';
                const hdr = document.querySelector('.amap header');
                if (hdr) {
                    hdr.style.fontSize = '22px';
                    const buttons = hdr.querySelectorAll('button');
                    for (let i = 0; i < buttons.length; i++) {
                        buttons[i].style.fontSize = '20px';
                    }
                }
                const chips = document.getElementById('chips');
                if (chips) {
                    chips.innerHTML =
                        '<span class="clk"><b>14:32</b> Thu Dec 24</span>' +
                        '<span><b>68°F</b> Partly Cloudy · 52% RH</span>' +
                        '<span><b>2 / 17</b> lights on</span>' +
                        '<span><b>HA</b> Connected · Kiosk</span>';
                }
            }"""
        )
        page.wait_for_timeout(50)

    def _pan_drag(self, page, start_x, start_y, dx, dy, steps=10):
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        for i in range(1, steps + 1):
            page.mouse.move(start_x + dx * i / steps, start_y + dy * i / steps)
        page.mouse.up()

    def _rooms_rect(self, page):
        return page.evaluate(
            """() => {
                const r = document.getElementById('gRooms').getBoundingClientRect();
                return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
            }"""
        )

    def _stage_and_svg_metrics(self, page):
        return page.evaluate(
            """() => {
                const core = window.amap.core;
                const stage = document.getElementById('stage').getBoundingClientRect();
                const svgRect = core.svg.getBoundingClientRect();
                return {
                    cw: core.svg.clientWidth,
                    ch: core.svg.clientHeight,
                    svgRect: { left: svgRect.left, top: svgRect.top, width: svgRect.width, height: svgRect.height },
                    stage: { left: stage.left, top: stage.top, right: stage.right, bottom: stage.bottom, width: stage.width, height: stage.height },
                    pxToUnit: core.pxToUnit(),
                    vb: Object.assign({}, core.VB),
                    base: Object.assign({}, core.BASE),
                };
            }"""
        )

    def _wait_for_service_calls(self, min_count=1, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            calls = self.mock_ha_store.get_calls()
            if len(calls) >= min_count:
                return calls
            time.sleep(0.05)
        return self.mock_ha_store.get_calls()

    def test_960x600_100pct_scale_px_to_unit_and_1_to_1_pan(self):
        context, page = self._open_map_page(960, 600)
        try:
            m = self._stage_and_svg_metrics(page)
            expected_scale = max(m["vb"]["w"] / m["cw"], m["vb"]["h"] / m["ch"])
            self.assertAlmostEqual(m["pxToUnit"], expected_scale, places=4)
            # Landscape 960x600 is height-constrained (cw/ch > 1400/850)
            self.assertGreater(m["vb"]["h"] / m["ch"], m["vb"]["w"] / m["cw"])
            self.assertAlmostEqual(m["pxToUnit"], m["vb"]["h"] / m["ch"], places=4)

            cx = m["svgRect"]["left"] + m["svgRect"]["width"] * 0.5
            cy = m["svgRect"]["top"] + m["svgRect"]["height"] * 0.5

            # 200px horizontal pan drag
            before_h = self._rooms_rect(page)
            self._pan_drag(page, cx, cy, 200, 0)
            after_h = self._rooms_rect(page)
            moved_x = after_h["left"] - before_h["left"]
            self.assertLessEqual(
                abs(moved_x - 200.0),
                4.0,
                f"Expected ~200px horizontal pan travel (within 2%), got {moved_x:.2f}px",
            )

            # Reset and test 200px vertical pan drag
            page.evaluate("() => window.amap.core.homeVB()")
            before_v = self._rooms_rect(page)
            self._pan_drag(page, cx, cy, 0, 200)
            after_v = self._rooms_rect(page)
            moved_y = after_v["top"] - before_v["top"]
            self.assertLessEqual(
                abs(moved_y - 200.0),
                4.0,
                f"Expected ~200px vertical pan travel (within 2%), got {moved_y:.2f}px",
            )
        finally:
            context.close()

    def test_960x600_200pct_text_scale_px_to_unit_and_1_to_1_pan(self):
        context, page = self._open_map_page(960, 600)
        try:
            m100 = self._stage_and_svg_metrics(page)
            self._apply_200pct_text_scale_and_full_chips(page)
            m200 = self._stage_and_svg_metrics(page)

            # Header grew so #svg height shrank noticeably at 200% text scale
            self.assertLess(m200["ch"], m100["ch"] - 40)
            expected_scale = max(m200["vb"]["w"] / m200["cw"], m200["vb"]["h"] / m200["ch"])
            self.assertAlmostEqual(m200["pxToUnit"], expected_scale, places=4)
            self.assertAlmostEqual(m200["pxToUnit"], m200["vb"]["h"] / m200["ch"], places=4)
            self.assertGreater(m200["pxToUnit"], m100["pxToUnit"])

            cx = m200["svgRect"]["left"] + m200["svgRect"]["width"] * 0.5
            cy = m200["svgRect"]["top"] + m200["svgRect"]["height"] * 0.5

            # 200px horizontal pan drag
            before_h = self._rooms_rect(page)
            self._pan_drag(page, cx, cy, 200, 0)
            after_h = self._rooms_rect(page)
            moved_x = after_h["left"] - before_h["left"]
            self.assertLessEqual(
                abs(moved_x - 200.0),
                4.0,
                f"Expected ~200px horizontal pan travel at 200% scale, got {moved_x:.2f}px",
            )

            # Reset and test 200px vertical pan drag (start near top of svg so drag stays inside viewport)
            page.evaluate("() => window.amap.core.homeVB()")
            start_y = m200["svgRect"]["top"] + 40
            before_v = self._rooms_rect(page)
            self._pan_drag(page, cx, start_y, 0, 200)
            after_v = self._rooms_rect(page)
            moved_y = after_v["top"] - before_v["top"]
            self.assertLessEqual(
                abs(moved_y - 200.0),
                4.0,
                f"Expected ~200px vertical pan travel at 200% scale, got {moved_y:.2f}px",
            )
        finally:
            context.close()

    def test_brightness_drag_scaling_at_100pct_and_200pct_960x600(self):
        for scale_200 in (False, True):
            self.mock_ha_store.reset(brightness=153, state="on")
            context, page = self._open_map_page(960, 600)
            try:
                if scale_200:
                    self._apply_200pct_text_scale_and_full_chips(page)

                info = page.evaluate(
                    """() => {
                        const core = window.amap.core;
                        const g = core.gLamps.querySelector('g[data-light="light.living_room_lr1"]');
                        const r = g.getBoundingClientRect();
                        return {
                            x: r.left + r.width / 2,
                            y: r.top + r.height / 2,
                            b0: core.brightness('light.living_room_lr1') || 100,
                            pxToUnit: core.pxToUnit(),
                            vb: Object.assign({}, core.VB),
                        };
                    }"""
                )

                drag_px = 45
                page.mouse.move(info["x"], info["y"])
                page.mouse.down()
                for dy in range(3, drag_px + 1, 3):
                    page.mouse.move(info["x"], info["y"] - dy)

                mid = page.evaluate(
                    """() => ({
                        mode: window.amap.core.act ? window.amap.core.act.mode : null,
                        ringPct: window.amap.core.ringPct,
                        vb: Object.assign({}, window.amap.core.VB),
                    })"""
                )
                page.mouse.up()

                expected_pct = max(0, min(100, round(info["b0"] + drag_px * 0.28 * info["pxToUnit"])))
                self.assertEqual(mid["mode"], "bright", f"scale_200={scale_200}")
                self.assertLessEqual(
                    abs(mid["ringPct"] - expected_pct),
                    1,
                    f"scale_200={scale_200}: expected ringPct~{expected_pct}, got {mid['ringPct']}",
                )
                self.assertEqual(mid["vb"]["x"], info["vb"]["x"])
                self.assertEqual(mid["vb"]["y"], info["vb"]["y"])

                calls = self._wait_for_service_calls(1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["service"], "turn_on")
            finally:
                context.close()

    def test_repeated_aggressive_diagonal_pans_and_wheel_zooms_stay_clamped(self):
        context, page = self._open_map_page(960, 600)
        try:
            m = self._stage_and_svg_metrics(page)
            cx = m["svgRect"]["left"] + m["svgRect"]["width"] * 0.5
            cy = m["svgRect"]["top"] + m["svgRect"]["height"] * 0.5
            base = m["base"]
            margin_x = min(200.0, base["w"] * 0.25)
            margin_y = min(150.0, base["h"] * 0.25)

            directions = [
                (380, 260),
                (-380, 260),
                (380, -260),
                (-380, -260),
            ]
            for dx, dy in directions:
                page.evaluate("() => window.amap.core.homeVB()")
                # 5 repeated aggressive diagonal pan drags
                for _ in range(5):
                    self._pan_drag(page, cx, cy, dx, dy, steps=6)
                # Also apply wheel zoom in and wheel zoom out at the clamped edge
                page.evaluate(
                    """([x, y]) => {
                        const core = window.amap.core;
                        for (const deltaY of [-120, -120, 120, 120, 120]) {
                            core.svg.dispatchEvent(new WheelEvent('wheel', {
                                bubbles: true, cancelable: true, clientX: x, clientY: y, deltaY
                            }));
                        }
                    }""",
                    [cx, cy],
                )

                state = page.evaluate(
                    """() => {
                        const core = window.amap.core;
                        const rooms = document.getElementById('gRooms').getBoundingClientRect();
                        const stage = document.getElementById('stage').getBoundingClientRect();
                        return {
                            vb: Object.assign({}, core.VB),
                            rooms: { left: rooms.left, top: rooms.top, right: rooms.right, bottom: rooms.bottom },
                            stage: { left: stage.left, top: stage.top, right: stage.right, bottom: stage.bottom },
                        };
                    }"""
                )
                vb = state["vb"]
                rooms = state["rooms"]
                stage = state["stage"]

                # Guaranteed overlap between VB and BASE
                overlap_x = min(vb["x"] + vb["w"], base["x"] + base["w"]) - max(vb["x"], base["x"])
                overlap_y = min(vb["y"] + vb["h"], base["y"] + base["h"]) - max(vb["y"], base["y"])
                self.assertGreaterEqual(
                    overlap_x,
                    margin_x - 1e-6,
                    f"dir=({dx},{dy}) horizontal BASE overlap {overlap_x} < {margin_x}: vb={vb}",
                )
                self.assertGreaterEqual(
                    overlap_y,
                    margin_y - 1e-6,
                    f"dir=({dx},{dy}) vertical BASE overlap {overlap_y} < {margin_y}: vb={vb}",
                )

                # #gRooms must remain visibly intersecting #stage
                vis_x = min(rooms["right"], stage["right"]) - max(rooms["left"], stage["left"])
                vis_y = min(rooms["bottom"], stage["bottom"]) - max(rooms["top"], stage["top"])
                self.assertGreater(vis_x, 0, f"dir=({dx},{dy}) #gRooms pushed horizontally outside #stage")
                self.assertGreater(vis_y, 0, f"dir=({dx},{dy}) #gRooms pushed vertically outside #stage")

            # Verify #bHome and dblclick still reset to BASE
            document_home = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    document.querySelector('#bHome').click();
                    const afterHome = Object.assign({}, core.VB);
                    core.VB.x = 500;
                    core.VB.y = 300;
                    core.applyVB();
                    core.svg.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
                    const afterDbl = Object.assign({}, core.VB);
                    return { base: Object.assign({}, core.BASE), afterHome, afterDbl };
                }"""
            )
            self.assertEqual(document_home["afterHome"], document_home["base"])
            self.assertEqual(document_home["afterDbl"], document_home["base"])
        finally:
            context.close()

    def test_zero_dimensions_and_non_finite_vb_never_produce_nan_or_infinity(self):
        context, page = self._open_map_page(960, 600)
        try:
            result = page.evaluate(
                """() => {
                    const core = window.amap.core;
                    const origSvg = core.svg;
                    const checks = [];

                    function makeFakeSvg(cw, ch, rw, rh) {
                        let attr = '';
                        return {
                            clientWidth: cw,
                            clientHeight: ch,
                            getBoundingClientRect: function () {
                                return { width: rw, height: rh };
                            },
                            setAttribute: function (k, v) {
                                if (k === 'viewBox') attr = v;
                            },
                            getAttr: function () { return attr; },
                        };
                    }

                    const cases = [
                        { name: 'zero_both', cw: 0, ch: 0, rw: 0, rh: 0 },
                        { name: 'zero_client_fallback_rect', cw: 0, ch: 0, rw: 960, rh: 495 },
                        { name: 'zero_width_only', cw: 0, ch: 495, rw: 0, rh: 495 },
                        { name: 'zero_height_only', cw: 960, ch: 0, rw: 960, rh: 0 },
                        { name: 'negative_dims', cw: -10, ch: -20, rw: -5, rh: -5 },
                        { name: 'nan_dims', cw: NaN, ch: Infinity, rw: NaN, rh: Infinity },
                    ];

                    for (let i = 0; i < cases.length; i++) {
                        const c = cases[i];
                        const fake = makeFakeSvg(c.cw, c.ch, c.rw, c.rh);
                        core.svg = fake;
                        core.VB = Object.assign({}, core.BASE);
                        const sc = core.pxToUnit();
                        core.VB.x = core.VB.x - 100 * sc;
                        core.VB.y = core.VB.y - 100 * sc;
                        core.applyVB();
                        checks.push({
                            name: c.name,
                            sc: sc,
                            finitePos: typeof sc === 'number' && isFinite(sc) && sc > 0,
                            viewBox: fake.getAttr(),
                        });
                    }

                    // Also test non-finite VB values directly
                    core.svg = origSvg;
                    core.VB = { x: NaN, y: Infinity, w: 0, h: -10 };
                    const scBadVb = core.pxToUnit();
                    core.applyVB();
                    const attrBadVb = core.svg.getAttribute('viewBox');

                    return { checks, scBadVb, attrBadVb };
                }"""
            )
            for chk in result["checks"]:
                self.assertTrue(chk["finitePos"], f"pxToUnit() not finite positive for {chk}")
                self.assertNotIn("NaN", chk["viewBox"], f"NaN in viewBox for {chk}")
                self.assertNotIn("Infinity", chk["viewBox"], f"Infinity in viewBox for {chk}")
                parts = [float(p) for p in chk["viewBox"].split()]
                self.assertEqual(len(parts), 4)
                for p in parts:
                    self.assertTrue(math.isfinite(p), f"Non-finite viewBox component in {chk}")
                if chk["name"] == "zero_client_fallback_rect":
                    self.assertAlmostEqual(chk["sc"], 850.0 / 495.0, places=4)

            self.assertTrue(math.isfinite(result["scBadVb"]) and result["scBadVb"] > 0)
            self.assertNotIn("NaN", result["attrBadVb"])
            self.assertNotIn("Infinity", result["attrBadVb"])
        finally:
            context.close()

    def test_chrome56_es5_syntax_compatibility(self):
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        proc = subprocess.run(["node", "--check", amap_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        with open(amap_path, "r", encoding="utf-8") as f:
            src = f.read()

        # Verify modified/added methods use strict ES5 constructs
        for method_sig in ("  pxToUnit() {", "  clampVB() {", "  applyVB() {"):
            idx = src.find(method_sig)
            self.assertNotEqual(idx, -1, f"Missing {method_sig}")
            # Slice up to the next 2-space-indented method or closing brace
            end = src.find("\n  }", idx)
            self.assertNotEqual(end, -1, f"Could not locate end of {method_sig}")
            body = src[idx:end + 4]
            self.assertIsNone(re.search(r"\b(let|const)\b", body), f"ES6 let/const in {method_sig}")
            self.assertNotIn("=>", body, f"Arrow function in {method_sig}")
            self.assertNotIn("`", body, f"Template literal in {method_sig}")
            self.assertNotIn("?.", body, f"Optional chaining in {method_sig}")
            self.assertNotIn("??", body, f"Nullish coalescing in {method_sig}")
            self.assertNotIn("Number.isFinite", body, f"Number.isFinite in {method_sig}")


if __name__ == "__main__":
    unittest.main()
